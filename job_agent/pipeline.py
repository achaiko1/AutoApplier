"""The processing pipeline:
discover -> normalize/dedupe -> qualify -> resolve to employer ATS -> prioritize ->
apply (fill, validate, submit, verify) -> persist -> sync tracker.

Every step persists its state in SQLite, so a restart resumes where it stopped.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from .config import ConfigStore, Settings, data_dir
from .db import DB, iso, parse_iso
from .accounts import Accounts
from .http import Http
from .models import JobStatus, RawJob, utcnow
from .profile.answers import AnswerEngine, JobContext
from .profile.llm import LLM
from .qualify.geo import Geocoder
from .qualify.scoring import Qualifier
from .qualify.titles import TitleMatcher
from .resolver import Resolver
from .sources import REGISTRY, SourceContext, parse_ats_url
from .tracking.sheets import Tracker, app_id

log = logging.getLogger("job_agent.pipeline")
SUBMITTABLE = {"greenhouse", "lever", "ashby", "workday"}


def form_url(r) -> str:
    """The URL of the employer's actual application form (computed at apply time, because
    re-discovery refreshes apply_url with whatever the source lists)."""
    ats, slug, jid, url = r["ats"], r["ats_company"], r["ats_job_id"], r["apply_url"] or r["url"]
    if ats == "greenhouse" and slug and jid:
        return f"https://job-boards.greenhouse.io/embed/job_app?for={slug}&token={jid}"
    if ats == "ashby" and slug and jid:
        return f"https://jobs.ashbyhq.com/{slug}/{jid}/application"
    if ats == "lever" and slug and jid:
        return f"https://jobs.lever.co/{slug}/{jid}/apply"
    return url


def submit_host(r) -> str:
    """The site that receives a submission, for the pause between two submissions to one site. Greenhouse,
    Lever and Ashby host every employer on one site; each employer's Workday career site is its own host."""
    ats = r["ats"] or ""
    if ats == "workday" and r["ats_company"]:
        return "workday:" + str(r["ats_company"]).split("/", 1)[0].lower()
    return ats


# bump when qualification logic changes, so queued jobs are re-checked after an update
RULES_VERSION = 13


def _words(t: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9+#]+", (t or "").lower()) if w not in ("software", "engineer", "developer", "the", "and", "of", "-")}


# Area order inside each match phase (the user's ranking, 2026-12-11). Lower rank = applied to first.
AREA_REGIONS = [
    {"id": "lower_manhattan", "name": "Lower Manhattan (SoHo, Tribeca, FiDi, Village)", "kind": "polygon",
     "coordinates": [[40.7003, -74.0193], [40.709, -73.998], [40.7106, -73.9776], [40.7330, -73.9730],
                     [40.7415, -74.0095], [40.715, -74.017]],
     "priority": 1, "rank": 1, "mode": "include", "enabled": True, "bonus": 0.06},
    {"id": "hoboken_jc", "name": "Hoboken / Jersey City", "kind": "circle", "center": [40.731, -74.040],
     "radius_km": 4.5, "priority": 2, "rank": 3, "mode": "include", "enabled": True, "bonus": 0.04},
    {"id": "bergen_commute", "name": "Bergen County commute area", "kind": "circle", "center": [40.9793, -74.1165],
     "radius_km": 22, "priority": 2, "rank": 4, "mode": "include", "enabled": True, "bonus": 0.02},
]
AREA_RANKS = {"manhattan": 2, "brooklyn": 2, "queens": 2, "bronx": 2, "staten_island": 2,
              "northern_nj": 6, "greater_metro": 7}
REMOTE_RANK = 5


def apply_area_order(st: Settings) -> None:
    loc = st.location
    have = {r.id for r in loc.regions}
    from .config import Region
    loc.regions = [Region(**r) for r in AREA_REGIONS if r["id"] not in have] + loc.regions
    for r in loc.regions:
        if r.id in AREA_RANKS:
            r.rank = AREA_RANKS[r.id]
    loc.remote.rank = REMOTE_RANK


def _metric(db, platform, what, n=1) -> None:
    try:
        from .metrics import count
        count(db, platform or "other", what, n)
    except Exception:
        log.debug("metric count failed", exc_info=True)


def pace_wait(pace: float, last_start: float, now: float | None = None) -> float:
    """Seconds a browser still waits before its next application under the user's pace (0 = go now).
    One clock reading and never negative, so the wait can go straight to time.sleep()."""
    if not pace or not last_start:
        return 0.0
    now = time.time() if now is None else now
    return max(0.0, pace - (now - last_start))


def update_pending() -> bool:
    """The auto-updater asks for a pause: finish the applications in progress, start no new ones."""
    f = data_dir() / "update.drain"
    try:
        return f.exists() and time.time() - f.stat().st_mtime < 45 * 60
    except OSError:
        return False


def interviewed_for(company: str, title: str, interviews: list[dict]) -> str | None:
    """The interview entry for this same company and role, if any (so the same role isn't sent again)."""
    co = re.sub(r"[^a-z0-9]", "", (company or "").lower())
    for i in interviews:
        ic = re.sub(r"[^a-z0-9]", "", (i.get("company") or "").lower())
        if not ic or not co or not (ic in co or co in ic) or not i.get("role"):
            continue
        a, b = _words(i["role"]), _words(title)
        if (a and b and len(a & b) / len(a | b) >= 0.6) or (not a and not b):
            return f"{i['company']}, {i['role']}"
    return None


def tier_case(tiers: list[float]) -> str:
    """SQL rank of a job's match phase: 0 for the top tier (e.g. 90+), 1 for the next (80+), and so on."""
    ts = sorted({float(t) for t in tiers or [90]}, reverse=True)
    whens = " ".join(f"WHEN match_score >= {t} THEN {i}" for i, t in enumerate(ts))
    return f"CASE {whens} ELSE {len(ts)} END"


def current_tier(jobs: list, tiers: list[float]) -> float | None:
    """The phase the agent is in: the highest tier that still has a job waiting."""
    for t in sorted(tiers, reverse=True):
        if any((r["match_score"] or 0) >= t for r in jobs):
            return t
    return None


YEARLY_CAP = re.compile(r"(?:submit|send|make)?\s*up to (\w+) applications? (?:per|a|each|in a) (?:calendar )?year", re.I)
_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}


def yearly_cap(description: str) -> int | None:
    """Some firms (e.g. Optiver) accept only N applications per candidate per year: spend them on the best matches."""
    m = YEARLY_CAP.search(description or "")
    if not m:
        return None
    w = m.group(1).lower()
    return int(w) if w.isdigit() else _WORDS.get(w)


class Pipeline:
    def __init__(self, store: Optional[ConfigStore] = None, db: Optional[DB] = None):
        self.store = store or ConfigStore()
        self._sync_lock = threading.Lock()
        self._attention_lock = threading.RLock()
        self._qualify_lock = threading.Lock()
        self.db = db or DB()
        self.http = Http(rps_per_host=self.settings.rate_limits.discovery_requests_per_second)
        self.resolver = Resolver(self.http, self.store)
        from .reroute import Rerouter
        self.rerouter = Rerouter(self.db, self.store, self.resolver, SUBMITTABLE)

    @property
    def settings(self) -> Settings:
        return self.store.settings()

    # ------------------------------------------------------------------ control state
    def state(self) -> str:
        return self.db.get_state("run_state", "stopped")

    def set_state(self, s: str) -> None:
        self.db.set_state("run_state", s)
        self.db.log("control", f"state -> {s}")

    def killed(self) -> bool:
        return (self.store.root / "KILL").exists() or self.state() == "stopped"

    # ------------------------------------------------------------------ discovery
    def _links_from_resume(self, prof):
        """Fill empty GitHub / LinkedIn fields from links printed on the candidate's own resume."""
        need_project = any(not pr.get("link") for pr in prof.projects)
        if prof.github and prof.linkedin and not need_project:
            return prof
        try:
            import re as _re
            from .config import data_dir
            from .profile.resume import extract_links, extract_text
            res = prof.default_resume()
            path = data_dir() / "resumes" / res.filename if res else None
            links = extract_links(path) if path else []
            text = (extract_text(path) if path else "") + "\n" + "\n".join(links)
        except Exception:
            return prof
        changed = False
        repos = list(dict.fromkeys(m.group(0) for u in links
                                   for m in [_re.match(r"https?://(www\.)?github\.com/[^/?#]+/[^/?#]+", u)] if m))
        demos = [u for u in links if u.startswith("http") and not _re.search(r"linkedin\.com|github\.com", u)]
        for i, pr in enumerate(prof.projects):
            if not pr.get("link") and i < len(repos):
                pr["link"] = repos[i]
                changed = True
            if not pr.get("demo") and i < len(demos):
                pr["demo"] = demos[i]
                changed = True
        gh = _re.search(r"(?:https?://)?(?:www\.)?github\.com/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?", text or "")
        li = _re.search(r"(?:https?://)?(?:www\.)?linkedin\.com/in/[A-Za-z0-9_%-]+", text or "")
        if gh and not prof.github:
            prof.github = gh.group(0) if gh.group(0).startswith("http") else "https://" + gh.group(0)
            changed = True
        if li and not prof.linkedin:
            prof.linkedin = li.group(0) if li.group(0).startswith("http") else "https://" + li.group(0)
            changed = True
        if changed:
            self.store.save_profile(prof)
            self.db.log("profile", "added links found on your resume to the profile")
        return prof

    def _mailbox(self):
        """Read-only Gmail for emailed verification codes, when the Google sign-in includes it."""
        try:
            from .mailbox import Mailbox
            mb = Mailbox()
            return mb if mb.ok else None
        except Exception:
            return None

    def discover(self, only: Optional[list[str]] = None, qualify_each: bool = True) -> dict:
        s = self.settings
        tm = TitleMatcher(s.titles.families, s.titles.exclude_keywords, s.titles.extra_include_patterns)
        found_boards: list[tuple[str, str, str]] = []
        ctx = SourceContext(http=self.http, store=self.store, settings=s, title_filter=tm.quick_filter,
                            on_ats_found=lambda a, slug, name: found_boards.append((a, slug, name)),
                            max_age_days=s.freshness.max_age_days)
        summary = {}
        last_runs = self.db.get_state("source_last_run", {})
        # slow sources last, so new postings on the fast boards reach the queue first (Workday took 30 minutes)
        for sid, cls in sorted(REGISTRY.items(), key=lambda kv: kv[0] in ("workday",)):
            toggle = s.sources.get(sid)
            if only and sid not in only:
                continue
            if not only and (toggle is not None and not toggle.enabled):
                continue
            src = cls(ctx, (toggle.options if toggle else {}))
            missing = src.missing_requirements()
            if missing:
                summary[sid] = {"skipped": f"needs {', '.join(missing)}"}
                continue
            min_int = float(src.options.get("min_interval_minutes", getattr(cls, "min_interval_minutes", 0)))
            last = parse_iso(last_runs.get(sid))
            if not only and min_int and last and utcnow() - last < timedelta(minutes=min_int):
                summary[sid] = {"skipped": "rate interval"}
                continue
            started = iso(utcnow())
            if min_int:
                # recorded up front: a slow source cut off by a restart must not run again every cycle and keep
                # the whole scan from finishing (Workday, 2026-12-16: the scan never completed for 7 hours)
                last_runs[sid] = started
                self.db.set_state("source_last_run", last_runs)
            n = new = 0
            err = None
            try:
                for raw in src.fetch():
                    n += 1
                    _, is_new = self.db.upsert_job(raw)
                    new += int(is_new)
                    if qualify_each and is_new and new % 150 == 0:
                        self.qualify()  # big sources (100+ boards) take minutes: start filling the queue
            except Exception as e:
                from .redact import redact
                err = redact(f"{type(e).__name__}: {e}")
                log.warning("source %s failed: %s", sid, err)
            self.db.x("INSERT INTO source_runs(source,started_at,finished_at,ok,found,new,error) VALUES(?,?,?,?,?,?,?)",
                      (sid, started, iso(utcnow()), int(err is None), n, new, err))
            last_runs[sid] = started
            self.db.set_state("source_last_run", last_runs)
            summary[sid] = {"found": n, "new": new, **({"error": err[:200]} if err else {}), **ctx.stats.get(sid, {})}
            if ctx.stats.get(sid, {}).get("rate_limited"):
                _metric(self.db, sid, "rate_limited", int(ctx.stats[sid]["rate_limited"]))
            msg = f"{sid}: {n} postings, {new} new" + (f" (error: {err[:120]})" if err else "")
            if new and qualify_each:
                # qualify as each source finishes, so the queue fills during a long first scan
                q = self.qualify()
                msg += f"; qualified {q.get('qualified', 0)}"
            self.db.log("discover", msg)
        self.db.set_state("source_last_run", last_runs)
        try:
            found_boards += self.probe_greenhouse_boards()
        except Exception as e:
            log.warning("greenhouse board probe failed: %s", e)
        added = sum(self.store.add_company(a, slug, name, note="found on a job board or list") for a, slug, name in found_boards)
        if added:
            summary["registry"] = {"boards_added": added}
        self.db.log("discover", json.dumps(summary)[:1900])
        return summary

    def probe_greenhouse_boards(self, limit: int = 60, days: int = 30) -> list[tuple[str, str, str]]:
        """Greenhouse boards never show a CAPTCHA and carry most of the sends (2026-12-16), so every employer seen
        on a job-search site without a known board is checked once a month for a public Greenhouse board under
        its name (the public Job Board API, the same one the scan reads)."""
        data = self.store.companies()
        norm = lambda x: re.sub(r"[^a-z0-9]", "", str(x or "").lower())
        known = {norm(c.get(k)) for a, lst in data.items() if isinstance(lst, list) and not a.startswith("_")
                 for c in lst if isinstance(c, dict) for k in ("slug", "name")}
        probed = self.db.get_state("gh_probed") or {}
        cutoff = iso(utcnow() - timedelta(days=days))
        rows = self.db.q("SELECT company, count(*) n FROM jobs WHERE first_seen_at>=? AND company IS NOT NULL AND "
                         "(ats IS NULL OR ats NOT IN ('greenhouse')) GROUP BY company ORDER BY n DESC LIMIT 2000",
                         (iso(utcnow() - timedelta(days=30)),))
        found: list[tuple[str, str, str]] = []
        tried = 0
        for r in rows:
            name = r["company"]
            key = norm(re.sub(r",?\s+(inc|llc|ltd|corp|corporation|co|company|group|technologies|labs)\.?$", "", name,
                              flags=re.I))
            if not key or len(key) < 3 or key in known or norm(name) in known or probed.get(key, "") >= cutoff:
                continue
            if tried >= limit:
                break
            tried += 1
            probed[key] = iso(utcnow())
            try:
                board = self.http.get_json(f"https://boards-api.greenhouse.io/v1/boards/{key}")
            except Exception:
                continue
            bname = norm((board or {}).get("name"))
            if bname and (bname == key or bname.startswith(key) or key.startswith(bname)):
                found.append(("greenhouse", key, name))
        self.db.set_state("gh_probed", probed)
        if found:
            self.db.log("discover", f"found {len(found)} new Greenhouse board(s): {', '.join(n for _, _, n in found)[:300]}")
        return found

    # ------------------------------------------------------------------ qualification
    def qualify(self, limit: int = 5000) -> dict:
        if not self._qualify_lock.acquire(blocking=False):
            return {"qualified": 0, "note": "another qualify pass is running"}
        try:
            out = self._qualify(limit)
            try:
                n = self.skip_capped_companies()
                if n:
                    out["company_limit_skipped"] = n
            except Exception as e:
                log.warning("company limit sweep failed: %s", e)
            return out
        finally:
            self._qualify_lock.release()

    def _qualify(self, limit: int) -> dict:
        s = self.settings
        prof = self.store.profile()
        q = Qualifier(s, prof, Geocoder(self.db, online=s.location.geocode_online, http=self.http))
        counts = {"qualified": 0, "rejected": 0, "skipped": 0}
        self.db.x("UPDATE jobs SET status='SUBMISSION_UNCERTAIN' WHERE status IN ('QUALIFIED','DISCOVERED','REJECTED') AND id IN "
                  "(SELECT job_id FROM attempts WHERE mode='live' AND submit_clicked=1 AND "
                  "status IN ('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN'))"
                  + (f" AND id NOT IN ({','.join(str(int(i)) for i in self.db.get_state('reapply_ok', []))})"
                     if self.db.get_state("reapply_ok", []) else ""))
        if self.db.get_state("rules_version") != RULES_VERSION:  # qualification rules changed in an update
            n = self.requalify_all() + (self.db.x("UPDATE jobs SET status='DISCOVERED' WHERE status IN "
                                                  "('NEEDS_REVIEW','UNSUPPORTED') AND duplicate_of IS NULL") or 0)
            self.db.set_state("rules_version", RULES_VERSION)
            self.db.log("qualify", f"rules updated: re-checking {n} queued/rejected jobs")
        # jobs already on an employer form first (no network needed), so a re-check never empties the queue
        rows = self.db.q("SELECT * FROM jobs WHERE status='DISCOVERED' AND duplicate_of IS NULL "
                         "ORDER BY (ats IS NULL), id LIMIT ?", (limit,))
        lookups = 0
        for r in rows:
            res = q.qualify(title=r["title"], description=r["description"], location=r["location"],
                            workplace_type=r["workplace_type"], employment_type=r["employment_type"],
                            posted_at=parse_iso(r["posted_at"]), salary=r["salary"],
                            live_on_employer_board=bool(REGISTRY.get(r["source"]) and REGISTRY[r["source"]].kind == "ats"
                                                        and r["last_seen_at"] and parse_iso(r["last_seen_at"]) and
                                                        (utcnow() - parse_iso(r["last_seen_at"])).days < 3))
            detail = res.to_dict()
            upd = dict(score=res.score, score_detail=detail, geo_priority=res.geo_priority, geo_label=res.geo_label,
                       seniority=res.seniority, workplace_type=r["workplace_type"] or res.workplace)
            if not res.qualified:
                self.db.update_job(r["id"], status=JobStatus.REJECTED.value, blocker="; ".join(res.reasons)[:500], **upd)
                counts["rejected"] += 1
                continue
            ats, apply_url = r["ats"], r["apply_url"]
            if not ats:
                if lookups >= 60:  # employer-page lookups are slow: the rest wait for the next pass
                    self.db.update_job(r["id"], **upd)
                    continue
                lookups += 1
                links = [r["apply_url"], r["url"]] + [o.get("link", "") for o in json.loads(r["extra"] or "{}").get("apply_options", [])]
                hit = self.resolver.resolve(r["company"], r["title"], [l for l in links if l])
                if hit:
                    ats, slug, jid, apply_url = hit
                    key = f"ats:{ats}:{slug.lower()}:{jid}"
                    other = self.db.one("SELECT job_id FROM dedupe_keys WHERE key=?", (key,))
                    if other and other[0] != r["id"]:
                        self.db.update_job(r["id"], status=JobStatus.DUPLICATE.value, duplicate_of=other[0], **upd)
                        self.db.x("UPDATE jobs SET sources=json_insert(sources,'$[#]',?) WHERE id=?", (r["source"], other[0]))
                        continue
                    self.db.x("INSERT OR IGNORE INTO dedupe_keys(key,job_id) VALUES(?,?)", (key, r["id"]))
                    upd.update(ats=ats, ats_company=slug, ats_job_id=jid)
                    if ats in ("greenhouse", "lever", "ashby", "smartrecruiters") and slug:
                        try:  # scan the whole board from now on: the employer likely has more matching roles
                            self.store.add_company(ats, slug, r["company"] or slug, note="found through a job-search listing")
                        except Exception:
                            pass
            gh_slug = upd.get("ats_company") or r["ats_company"]
            gh_id = upd.get("ats_job_id") or r["ats_job_id"]
            if ats == "greenhouse" and gh_slug and gh_id:
                # the embed form works even when the employer hosts its own careers page
                apply_url = f"https://job-boards.greenhouse.io/embed/job_app?for={gh_slug}&token={gh_id}"
            if not ats:
                self.db.update_job(r["id"], status=JobStatus.SKIPPED.value,
                                   blocker="no employer application form found for this listing", **upd)
                counts["skipped"] += 1
                continue
            if ats not in SUBMITTABLE:
                self.db.update_job(r["id"], status=JobStatus.UNSUPPORTED.value, apply_url=apply_url,
                                   blocker=f"{ats} submissions not automated yet", **upd)
                counts["skipped"] += 1
                continue
            self.db.update_job(r["id"], status=JobStatus.QUALIFIED.value, apply_url=apply_url, blocker=None, **upd)
            self.db.enqueue("job", app_id(r["id"]), {"status": "QUALIFIED"})
            counts["qualified"] += 1
        self.db.log("qualify", json.dumps(counts))
        return counts

    def requalify_all(self) -> int:
        """Re-run qualification after settings change (titles, regions, weights)."""
        n = self.db.x("UPDATE jobs SET status='DISCOVERED' WHERE status IN ('REJECTED','QUALIFIED') AND duplicate_of IS NULL")
        return n

    # ------------------------------------------------------------------ queue
    def queue(self, limit: int = 50, skip_ats: tuple = ()) -> list:
        s = self.settings
        tiers = s.freshness.tiers_hours
        m = s.match
        if not m.enabled:
            gate, gargs = "", ()
        elif LLM(s.llm, s.api_budget.max_llm_calls_per_application).configured:
            # Claude-scored jobs must clear the bar; unscored ones get scored right before applying
            gate = (" AND (match_detail IS NULL OR json_extract(match_detail,'$.deep') IS NULL "
                    "OR json_extract(match_detail,'$.deep.score') >= ?)")
            gargs = (m.min_apply,)
        else:
            gate, gargs = " AND (match_score IS NULL OR match_score >= ?)", (m.fallback_quick_min,)
        walls = sorted(f"{a}|{c}" for a, c in self.walled_companies())
        return self.db.q(
            """SELECT * FROM jobs WHERE status='QUALIFIED' AND duplicate_of IS NULL AND (COALESCE(attempts, 0) < 5 OR
                   (COALESCE(attempts, 0) < 12 AND (SELECT a.status FROM attempts a WHERE a.job_id=jobs.id
                    ORDER BY a.id DESC LIMIT 1) = 'NEEDS_REVIEW'))
               AND (not_before IS NULL OR not_before <= ?)
               AND lower(trim(company)) NOT IN (SELECT lower(trim(company)) FROM jobs WHERE status IN
                   ('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN') AND applied_at >= ?
                   GROUP BY lower(trim(company)) HAVING count(*) >= ?)
               AND lower(trim(company)) NOT IN (SELECT lower(trim(company)) FROM jobs WHERE status IN
                   ('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN') GROUP BY lower(trim(company)) HAVING count(*) >= ?)
               AND lower(trim(company)) NOT IN (SELECT lower(trim(company)) FROM jobs WHERE status IN
                   ('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN') AND applied_at >= ?
                   GROUP BY lower(trim(company)) HAVING count(*) >= ?)""" + gate + (
                " AND COALESCE(ats,'') NOT IN (" + ",".join("?" * len(skip_ats)) + ")" if skip_ats else "") + (
                " AND (COALESCE(ats,'') || '|' || lower(trim(COALESCE(NULLIF(ats_company,''), company)))) NOT IN (" +
                ",".join("?" * len(walls)) + ")" if walls else "") + """ ORDER BY
               CASE WHEN COALESCE(attempts, 0) > 0 THEN 1 ELSE 0 END,""" + tier_case(m.tiers) + """,
               """ + self._clean_send_case() + """,
               CASE WHEN posted_at IS NULL THEN 2
                    WHEN posted_at >= ? THEN 0 WHEN posted_at >= ? THEN 1 WHEN posted_at >= ? THEN 2 ELSE 3 END,
               CASE WHEN COALESCE(json_extract(score_detail,'$.components.min_years'), 0) < 1 THEN 0
                    WHEN json_extract(score_detail,'$.components.min_years') <= 2 THEN 1 ELSE 2 END,
               COALESCE(json_extract(score_detail,'$.area_rank'), geo_priority * 10, 99),
               COALESCE(match_score, 0) DESC, score DESC LIMIT ?""",
            (iso(utcnow()), iso(utcnow() - timedelta(hours=24)), int(s.rate_limits.per_company_daily or 10 ** 6), int(s.rate_limits.per_company_total or 10 ** 6),
             iso(utcnow() - timedelta(days=self._cooldown()[1])), self._cooldown()[0],
             *gargs, *skip_ats, *walls, iso(utcnow() - timedelta(hours=tiers[0])),
             iso(utcnow() - timedelta(hours=tiers[1])), iso(utcnow() - timedelta(hours=tiers[2])), limit))

    def _cooldown(self) -> tuple[int, int]:
        """(sends, days): a company with this many sends within the last `days` rests until the window clears."""
        rl = self.settings.rate_limits
        n, d = int(rl.company_cooldown_after or 0), int(rl.company_cooldown_days or 0)
        return (n, d) if n > 0 and d > 0 else (10 ** 6, 1)

    # ------------------------------------------------------------ the candidate's daily allowance
    CAPTCHA_NOTE = ("Not sent: {ats} showed a CAPTCHA (the agent never solves them). Tried again automatically "
                    "when that site lets applications through")
    PILE = ("NEEDS_REVIEW", "BLOCKED", "CANDIDATE_ACTION")  # SUBMISSION_UNCERTAIN may be sent: never parked
    TRANSIENT = re.compile(r"could not fill|form rejected input|unresolved conditional|cover letter required but",
                           re.I)
    BEST_FIRST = ("COALESCE(json_extract(score_detail,'$.area_rank'), geo_priority * 10, 99), "
                  "COALESCE(match_score, 0) DESC, score DESC")

    def _day(self) -> str:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(self.settings.timezone)).strftime("%Y-%m-%d")

    def attention_used(self) -> int:
        st = self.db.get_state("attention_day", {}) or {}
        return int(st.get("n", 0)) if st.get("day") == self._day() else 0

    def _attention_add(self, n: int) -> None:
        self.db.set_state("attention_day", {"day": self._day(), "n": self.attention_used() + n})

    def attention_full(self) -> bool:
        mx = int(self.settings.attention_daily_max or 0)
        return bool(mx) and self.attention_used() >= mx

    def route_attention(self, job: dict, status: JobStatus, reason: str) -> tuple[JobStatus, dict]:
        """Where a result that would need the candidate goes: retried later when that usually works,
        shown to the candidate while today's allowance lasts, otherwise parked for a later day."""
        tries = int(job["attempts"] or 0) + 1
        v = self.settings.verification
        why = reason or ""
        if status == JobStatus.BLOCKED and re.search(r"captcha|bot check", why, re.I):
            self._wall_cache = None  # the company's other jobs leave this run at once (see walled_companies)
        if (status == JobStatus.BLOCKED and re.search(r"captcha|bot check", why, re.I)
                and getattr(v, "reroute", True)):
            # the employer may take the same application on another of its forms: send it there next
            from .reroute import preference
            try:
                cur = self.db.job(job["id"]) or job
                to = self.rerouter.try_job(cur, preference(self._rates(), SUBMITTABLE),
                                           f"{job['ats']} showed a bot check")
            except Exception as e:
                log.warning("looking for another form failed: %s", e)
                to = None
            if to:
                return JobStatus.QUALIFIED, {"not_before": None, "attempts": 0,
                                             "blocker": f"{job['ats']} showed a bot check; sending through {to} instead"}
        if (status == JobStatus.BLOCKED and re.search(r"captcha|bot check", why, re.I) and tries < v.max_tries
                and (job["ats"] or "") not in self._heavy_cached()):  # a site that nearly always checks: no retry
            return JobStatus.QUALIFIED, {"not_before": iso(utcnow() + timedelta(hours=v.retry_after_hours)),
                                         "blocker": f"bot check (try {tries}); tried again later"}
        if status == JobStatus.BLOCKED and re.search(r"captcha|bot check", why, re.I):
            # nothing the candidate is asked to do: not sent, and retried by itself if the site opens up
            return JobStatus.SKIPPED, {"blocker": self.CAPTCHA_NOTE.format(ats=job["ats"] or "this site")}
        if status == JobStatus.NEEDS_REVIEW and self.TRANSIENT.search(why) and tries < 2:
            return JobStatus.QUALIFIED, {"not_before": iso(utcnow() + timedelta(hours=1)),
                                         "blocker": f"{why[:150]} (tried again later)"}
        if status.value in self.PILE:
            with self._attention_lock:
                if self.attention_full():
                    return JobStatus.PARKED, {"parked_status": status.value}
                self._attention_add(1)
        return status, {}

    def release_parked(self) -> int:
        """Each day, the best parked items join the candidate's list, up to the daily allowance."""
        mx = int(self.settings.attention_daily_max or 0)
        with self._attention_lock:
            free = 10 ** 6 if not mx else mx - self.attention_used()
            if free <= 0:
                return 0
            rows = self.db.q(f"SELECT id, parked_status FROM jobs WHERE status='PARKED' ORDER BY {self.BEST_FIRST} "
                             "LIMIT ?", (free,))
            for r in rows:
                self.db.update_job(r["id"], status=r["parked_status"] or "NEEDS_REVIEW", parked_status=None)
            if rows and mx:
                self._attention_add(len(rows))
        if rows:
            self.db.log("apply", f"{len(rows)} parked applications moved to your list for today")
        return len(rows)

    # Ashby, Greenhouse and Lever turn spam protection on per employer: one company's form always shows a CAPTCHA
    # while another's never does (Dec 2026: 14 Ashby companies sent every time, 82 showed a CAPTCHA every time, 1
    # mixed). So a CAPTCHA is held against that company, not against the whole site (2026-12-16).
    PER_COMPANY_CAPTCHA = ("ashby", "greenhouse", "lever")
    WALL_PROBE_DAYS = 7  # a walled company gets one new try a week, to notice if it turned the check off

    def _company_captcha_stats(self) -> dict:
        """(ats, company) -> [live tries, CAPTCHA/bot-check stops, sends], all history (cached 5 minutes)."""
        c = getattr(self, "_wall_cache", None)
        if c and time.time() - c[0] < 300:
            return c[1]
        out: dict = {}
        for r in self.db.q("SELECT COALESCE(a.ats,j.ats,'') ats, lower(trim(COALESCE(NULLIF(j.ats_company,''), j.company))) co, "
                           "count(*) n, sum(a.status='BLOCKED' AND (a.reason LIKE '%CAPTCHA%' OR a.reason LIKE '%bot check%')) b, "
                           "sum(a.status IN ('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN')) s, max(a.started_at) last "
                           "FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.mode='live' GROUP BY 1, 2"):
            out[(r["ats"], r["co"])] = [r["n"], r["b"] or 0, r["s"] or 0, r["last"]]
        self._wall_cache = (time.time(), out)
        return out

    def walled_companies(self, probe: bool = True) -> set[tuple[str, str]]:
        """Companies whose form stopped at a CAPTCHA on 2+ tries and never let one through. Their jobs leave the
        automatic queue (the candidate can finish them with Finish all); one try a week checks for a change."""
        out = set()
        cutoff = iso(utcnow() - timedelta(days=self.WALL_PROBE_DAYS))
        day = iso(utcnow() - timedelta(hours=24))
        for (ats, co), (n, b, sent, last) in self._company_captcha_stats().items():
            if ats not in self.PER_COMPANY_CAPTCHA or sent or not b:
                continue
            # 2+ CAPTCHAs and never a send: walled (one probe a week). Tries that stopped at a question say nothing
            # about the CAPTCHA, so they no longer dilute the count (Baseten: 15 CAPTCHAs, never walled, 2026-12-17).
            # One CAPTCHA: the company's other jobs rest a day instead of being tried minutes later.
            if (b >= 2 and (not probe or (last or "") >= cutoff)) or (b == 1 and (last or "") >= day):
                out.add((ats, co))
        return out

    def _counts_for_site(self, ats: str, co: str) -> bool:
        """Whether a try says something about the whole site. At per-company sites only companies that have let an
        application through before count: a CAPTCHA at an untried or walled company is about that company."""
        if ats not in self.PER_COMPANY_CAPTCHA:
            return True
        st = self._company_captcha_stats().get((ats, co))
        return bool(st and st[2])

    def resting_ats(self) -> set[str]:
        """The sites the apply run skips right now. The on-call agent and the watchdog use the same answer, so they
        never 'restart the browsers' for jobs the run is skipping on purpose (2026-12-16)."""
        if not self.settings.live_mode:
            return set()
        out = set(self.bot_check_burst_ats()) | set(self.walled_ats())
        if self.attention_full():
            out |= set(self.bot_check_heavy_ats())
        return out

    def bot_check_heavy_ats(self) -> set[str]:
        """Platforms where at least half of the last 3 days' first tries ended at a bot check."""
        out = set()
        # each job's FIRST try only: re-tries of jobs that were already blocked once would make a site look
        # walled when fresh applications go through
        tally: dict[str, list[int]] = {}
        for r in self.db.q("SELECT COALESCE(a.ats,j.ats,'') ats, lower(trim(COALESCE(NULLIF(j.ats_company,''), j.company))) co, "
                           "(a.status='BLOCKED' AND (a.reason LIKE '%CAPTCHA%' OR a.reason LIKE '%bot check%')) b "
                           "FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.mode='live' AND a.started_at>=? AND "
                           "a.id=(SELECT min(id) FROM attempts WHERE job_id=a.job_id AND mode='live')",
                           (iso(utcnow() - timedelta(days=3)),)):
            if not self._counts_for_site(r["ats"], r["co"]):
                continue
            t = tally.setdefault(r["ats"], [0, 0])
            t[0] += 1
            t[1] += int(bool(r["b"]))
        for ats, (n, b) in tally.items():
            if n >= 5 and b / n >= 0.5:
                out.add(ats)
        return out

    def skip_repeat_roles(self) -> int:
        """Queued jobs for a role already applied to at that company (re-posts, other locations) leave the queue."""
        from .models import role_key
        done = {role_key(r["company"], r["title"]) for r in self.db.q(
            "SELECT company, title FROM jobs WHERE status IN ('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN')")}
        n = 0
        for r in self.db.q("SELECT id, company, title FROM jobs WHERE status='QUALIFIED'"):
            if role_key(r["company"], r["title"]) in done:
                self.db.update_job(r["id"], status=JobStatus.SKIPPED.value, blocker="same role already applied to")
                _metric(self.db, None, "duplicates_prevented")
                n += 1
        return n

    def skip_capped_companies(self) -> int:
        """Queued jobs at companies that already have the lifetime number of applications leave the queue."""
        n = self.skip_repeat_roles()
        # a job put back because its open questions are now answered gets up to 12 tries (requeue_answerable)
        n += self.db.xn("UPDATE jobs SET status='FAILED', blocker='tried 5 times without getting through' "
                        "WHERE status='QUALIFIED' AND COALESCE(attempts, 0) >= 5 AND (COALESCE(attempts, 0) >= 12 OR "
                        "COALESCE((SELECT a.status FROM attempts a WHERE a.job_id=jobs.id ORDER BY a.id DESC LIMIT 1), '')"
                        " != 'NEEDS_REVIEW')") or 0
        cap = int(self.settings.rate_limits.per_company_total or 0)
        if not cap:
            return n
        return n + self.db.xn(
            "UPDATE jobs SET status='SKIPPED', blocker='company already has ' || ? || ' applications' "
            "WHERE status IN ('QUALIFIED','DISCOVERED') AND lower(trim(company)) IN (SELECT lower(trim(company)) "
            "FROM jobs WHERE status IN ('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN') GROUP BY lower(trim(company)) "
            "HAVING count(*) >= ?)", (cap, cap))

    BENCH = (4, 8, 16)
    BENCH_MINUTES = 60
    BENCH_HOLD_HOURS = 12

    def worker_target(self) -> int:
        """How many browsers may apply right now. With adaptive_workers on, each of 4, 8 and 16 browsers runs
        for an hour; then the count that confirmed the most applications per hour (fewer CAPTCHAs breaking a
        tie) is kept for 12 hours, and the test repeats."""
        mx = max(1, int(self.settings.rate_limits.parallel_workers or 1))
        if not getattr(self.settings.rate_limits, "adaptive_workers", False):
            return mx
        c = getattr(self, "_wt_cache", None)
        if c and time.time() - c[0] < 60:
            return c[1]
        try:
            target = self._bench_step(mx)
        except Exception as e:
            log.warning("browser-count test failed: %s", e)
            target = mx
        self._wt_cache = (time.time(), target)
        return target

    def _bench_window(self, start: str, end: str) -> dict:
        r = self.db.one("SELECT count(*) n, sum(a.status='SUBMITTED_CONFIRMED') sent, sum(a.status='BLOCKED' AND "
                        "(a.reason LIKE '%CAPTCHA%' OR a.reason LIKE '%bot check%')) cap FROM attempts a "
                        "WHERE a.mode='live' AND a.started_at>=? AND a.started_at<?", (start, end))
        return {"tries": r["n"] or 0, "sent": r["sent"] or 0, "captcha": r["cap"] or 0}

    def _bench_step(self, mx: int) -> int:
        options = [n for n in self.BENCH if n <= mx] or [mx]
        if mx not in options:
            options.append(mx)
        b = self.db.get_state("worker_bench", {}) or {}
        now = utcnow()
        since = parse_iso(b.get("since"))
        if b.get("chosen"):
            if since and now - since < timedelta(hours=self.BENCH_HOLD_HOURS):
                return min(int(b["chosen"]), mx)
            b = {}  # time to test again
        if not b or not since:
            b = {"current": options[0], "since": iso(now), "results": {}}
            self.db.set_state("worker_bench", b)
            return options[0]
        if now - since >= timedelta(minutes=self.BENCH_MINUTES):
            res = self._bench_window(b["since"], iso(now))
            hours = (now - since).total_seconds() / 3600
            res["sent_per_hour"] = round(res["sent"] / hours, 2)
            b["results"][str(b["current"])] = res
            left = [n for n in options if str(n) not in b["results"]]
            if left:
                b.update(current=left[0], since=iso(now))
            else:
                best = max(options, key=lambda n: (b["results"][str(n)]["sent_per_hour"],
                                                   -b["results"][str(n)]["captcha"], -n))
                b.update(chosen=best, current=best, since=iso(now))
                self.db.log("apply", "browser-count test: " + ", ".join(
                    f"{n} browsers {b['results'][str(n)]['sent_per_hour']}/h sent, {b['results'][str(n)]['captcha']} CAPTCHAs"
                    for n in options) + f". Using {best} for the next {self.BENCH_HOLD_HOURS} hours")
            self.db.set_state("worker_bench", b)
        return min(int(b["current"]), mx)

    def workday_resting(self, hours: int = 24) -> bool:
        """Workday's Cloudflare Security Check showed in the last day: rest every Workday site (applying and
        scanning) for 24 hours, so the connection's standing can recover instead of being challenged again and
        again (2026-12-17: the same blocked jobs were retried every 20 minutes)."""
        from . import usage as _usage
        last = self.db.one("SELECT max(a.started_at) FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.mode='live' "
                           "AND COALESCE(a.ats,j.ats,'')='workday' AND a.reason LIKE '%Cloudflare%'")[0]
        if not last or last < iso(utcnow() - timedelta(hours=hours)):
            return False
        until = iso(parse_iso(last) + timedelta(hours=hours))
        try:
            if (_usage.get_value("workday_rest_until", "") or "") < until:
                _usage.set_value("workday_rest_until", until)
        except Exception:
            pass
        return True

    def walled_ats(self, probe_hours: float = 3) -> set[str]:
        """Sites where most tries in the last 14 days hit a bot check: skipped, except for one test try
        every few hours to notice when they let applications through again."""
        heavy = self.bot_check_heavy_ats()
        out = {"workday"} if self.workday_resting() else set()
        if not heavy:
            return out
        for ats in heavy:
            # a site that still lets a fair share through (25%+ sent over 3 days) gets one try every 30 minutes,
            # a site that almost never does gets one every few hours. Bot checks are never solved: those jobs skip.
            tries, sent = self.db.one(
                "SELECT count(*), sum(CASE WHEN a.status IN ('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN') THEN 1 ELSE 0 END) "
                "FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.mode='live' AND COALESCE(a.ats,j.ats,'')=? AND a.started_at>=?",
                (ats, iso(utcnow() - timedelta(days=3))))
            hours = 0.5 if tries and (sent or 0) / tries >= 0.25 else probe_hours
            since = iso(utcnow() - timedelta(hours=hours))
            recent = self.db.one("SELECT count(*) FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.mode='live' "
                                 "AND COALESCE(a.ats,j.ats,'')=? AND a.started_at>=?", (ats, since))[0]
            if recent:
                out.add(ats)
        return out

    def _rates(self) -> dict:
        """Measured clean-send rates per site (cached for 5 minutes)."""
        from .reroute import clean_send_rates
        c = getattr(self, "_rates_cache", None)
        if not c or time.time() - c[0] > 300:
            try:
                c = (time.time(), clean_send_rates(self.db))
            except Exception as e:
                log.warning("clean-send rates failed: %s", e)
                c = (time.time(), {})
            self._rates_cache = c
        return c[1]

    def _clean_send_case(self) -> str:
        """Within a match tier, jobs on the sites most likely to take an application cleanly go first: the
        measured share of live tries that went through without a bot check over the last 3 days (Greenhouse,
        Workday, then Lever, Ashby until there is data). Freshness, years and area order the rest."""
        from .reroute import preference
        order = preference(self._rates(), SUBMITTABLE)
        whens = " ".join(f"WHEN '{a}' THEN {i}" for i, a in enumerate(order) if re.fullmatch(r"[a-z0-9_]+", a))
        return f"CASE COALESCE(ats,'') {whens} ELSE {len(order)} END" if whens else "COALESCE(NULL, 0)"

    def reroute_walled(self, limit: int = 60, budget_s: float = 120.0) -> dict:
        """Move queued jobs (and jobs a bot check stopped) off sites that often show bot checks, onto
        another of the same employer's forms when it has one. See reroute.py."""
        from .reroute import preference, walled
        if not getattr(self.settings.verification, "reroute", True):
            return {"off": True}
        rates = self._rates()
        return self.rerouter.sweep(walled(rates), preference(rates, SUBMITTABLE), limit=limit, budget_s=budget_s)

    def _heavy_cached(self) -> set[str]:
        now = time.time()
        c = getattr(self, "_heavy_cache", None)
        if not c or now - c[0] > 300:
            try:
                c = (now, self.bot_check_heavy_ats() | self.bot_check_burst_ats())
            except Exception:
                c = (now, set())
            self._heavy_cache = c
        return c[1]

    def bot_check_burst_ats(self, minutes: int = 60) -> set[str]:
        """Platforms where most of the last hour's live tries hit a bot check or broke (timeouts, site errors).
        What one browser ran into is shared with all of them: those sites rest, and every browser works on
        other sites meanwhile."""
        out = set()
        rows = self.db.q("SELECT COALESCE(a.ats,j.ats,'') ats, lower(trim(COALESCE(NULLIF(j.ats_company,''), j.company))) co, "
                         "a.status, a.reason FROM attempts a JOIN jobs j ON j.id=a.job_id "
                         "WHERE a.mode='live' AND a.finished_at IS NOT NULL AND a.started_at>=? ORDER BY a.id DESC",
                         (iso(utcnow() - timedelta(minutes=minutes)),))
        last: dict[str, list[bool]] = {}
        for r in rows:
            if not self._counts_for_site(r["ats"], r["co"]):
                continue
            seen = last.setdefault(r["ats"], [])
            if len(seen) < 6:
                seen.append(r["status"] == "BLOCKED" and bool(re.search(r"captcha|bot check", r["reason"] or "", re.I)))
        for ats, hits in last.items():
            if ats and len(hits) >= 4 and sum(hits) >= 4:
                out.add(ats)
        # a site that is erroring for everyone right now (timeouts, crashes): 5 of its last 6 tries in 20 minutes
        broke: dict[str, list[bool]] = {}
        for r in self.db.q("SELECT COALESCE(a.ats,j.ats,'') ats, a.status FROM attempts a JOIN jobs j ON j.id=a.job_id "
                           "WHERE a.mode='live' AND a.finished_at IS NOT NULL AND a.started_at>=? ORDER BY a.id DESC",
                           (iso(utcnow() - timedelta(minutes=20)),)):
            seen = broke.setdefault(r["ats"], [])
            if len(seen) < 6:
                seen.append(r["status"] in ("FAILED", "FAILED_RETRYABLE"))
        for ats, hits in broke.items():
            if ats and len(hits) >= 5 and sum(hits) >= 5:
                out.add(ats)
        return out

    def _tz_offset(self) -> float:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(self.settings.timezone)).utcoffset().total_seconds() / 3600

    def submitted_today(self) -> int:
        return self.db.count_today(("SUBMITTED_CONFIRMED", "SUBMISSION_UNCERTAIN"), self._tz_offset())

    # ------------------------------------------------------------------ apply
    def run_applications(self, limit: int, live: Optional[bool] = None, stop_check=lambda: False,
                         keep_going=lambda: False) -> dict:
        """keep_going(): while it returns True (the cycle is still scanning and scoring), workers that run out
        of queued jobs wait for newly scored ones instead of stopping."""
        s = self.settings
        live = s.live_mode if live is None else live
        try:
            self._sync_resume()
        except Exception as e:
            log.warning("reading the resume's sections failed: %s", e)
        prof = self._links_from_resume(self.store.profile())
        llm = LLM()
        if llm.waiting():
            return {"attempted": 0, "note": f"waiting for Claude usage limit to reset ({llm.waiting()['until']})"}
        use_ai = llm.configured and s.application_mode != "deterministic"
        from .apply.worker import BrowserWorker  # playwright imported lazily
        out = {"attempted": 0}
        remaining = (s.daily_limit - self.submitted_today() if s.daily_limit > 0 else limit) if live else limit
        if remaining <= 0:
            return {"attempted": 0, "note": "daily limit reached"}
        todo = self.queue(limit=max(limit * 3, 30))
        if not todo and not keep_going():
            return out
        last_host: dict[str, float] = self.db.get_state("last_submit_by_host", {})
        deterministic = s.application_mode == "deterministic"
        lock = threading.Lock()

        def bump(k: str) -> None:
            with lock:
                out[k] = out.get(k, 0) + 1

        def apply_one(r, worker, llm, claimed=None) -> str:
            claimed = claimed if claimed is not None else []
            cur = self.db.job(r["id"])
            if cur is None or cur["status"] != JobStatus.QUALIFIED.value:
                return "next"  # changed since it was queued (skipped, applied, re-checked)
            r = cur
            if not self.db.claim(r, threading.current_thread().name):
                bump("claimed_elsewhere")  # the same posting is open in another browser right now
                _metric(self.db, r["ats"], "duplicates_prevented")
                return "next"
            claimed.append(r["id"])
            if llm.waiting():  # subscription/budget limit hit mid-run: pause until reset
                out["note"] = f"paused: Claude usage limit, resets {llm.waiting()['until']}"
                return "stop"
            if live and self.db.possibly_submitted(r["id"]) and r["id"] not in self.db.get_state("reapply_ok", []):
                # an earlier live attempt may have reached the employer: never send it twice
                self.db.update_job(r["id"], status=JobStatus.SUBMISSION_UNCERTAIN.value,
                                   blocker="sent earlier without a confirmation page; not re-sent")
                return "next"
            seen = interviewed_for(r["company"], r["title"], self.interviews())
            if seen:
                self.db.update_job(r["id"], status=JobStatus.SKIPPED.value,
                                   blocker=f"you already interviewed for this role ({seen}); use Apply again to send anyway")
                return "next"
            if self.db.already_applied(r["company"], r["title"],
                                       f"ats:{r['ats']}:{(r['ats_company'] or '').lower()}:{r['ats_job_id']}"):
                self.db.update_job(r["id"], status=JobStatus.SKIPPED.value, blocker="already applied")
                _metric(self.db, r["ats"], "duplicates_prevented")
                return "next"
            if live:
                total = self.db.one("SELECT count(*) FROM jobs WHERE lower(trim(company))=lower(trim(?)) AND status IN "
                                    "('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN')", (r["company"],))[0]
                if s.rate_limits.per_company_total and total >= s.rate_limits.per_company_total:
                    self.db.update_job(r["id"], status=JobStatus.SKIPPED.value,
                                       blocker=f"already {total} applications to {r['company']} (limit {s.rate_limits.per_company_total})")
                    bump("company_total_cap")
                    return "next"
                per_co = self.db.one("SELECT count(*) FROM jobs WHERE lower(trim(company))=lower(trim(?)) AND status IN "
                                     "('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN') AND applied_at>=?",
                                     (r["company"], iso(utcnow() - timedelta(hours=24))))[0]
                if s.rate_limits.per_company_daily and per_co >= s.rate_limits.per_company_daily:
                    bump("company_daily_cap")
                    return "next"
                cn, cd = self._cooldown()
                recent = self.db.one("SELECT count(*) FROM jobs WHERE lower(trim(company))=lower(trim(?)) AND status IN "
                                     "('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN') AND applied_at>=?",
                                     (r["company"], iso(utcnow() - timedelta(days=cd))))[0]
                if recent >= cn:
                    bump("company_cooldown")
                    return "next"  # stays queued; goes out once the company's week has passed
                cap = yearly_cap(r["description"] or "")
                if cap is not None:
                    this_year = self.db.one("SELECT count(*) FROM jobs WHERE lower(company)=lower(?) AND status IN "
                                            "('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN') AND applied_at>=?",
                                            (r["company"], iso(utcnow() - timedelta(days=365))))[0]
                    if this_year >= cap:
                        self.db.update_job(r["id"], status=JobStatus.SKIPPED.value,
                                           blocker=f"{r['company']} allows {cap} applications a year; already used")
                        return "next"
                host = submit_host(r)
                with lock:
                    wait = last_host.get(host, 0) + s.rate_limits.per_host_min_seconds - time.time()
                if wait > 0:
                    time.sleep(min(wait, 120))
            ctx = JobContext(company=r["company"], title=r["title"], location=r["location"],
                             description=r["description"] or "", geo_priority=r["geo_priority"],
                             applied_before=self.applied_to_company_before(r["company"], r["id"]),
                             rejected=self._rejected_labels(r["id"]))
            llm.begin_application()
            fit = None
            if s.match.enabled and llm.configured and not deterministic:
                detail = json.loads(r["match_detail"] or "{}")
                deep = detail.get("deep") or self._deep_match(r, prof, llm, detail)
                if llm.waiting():
                    out["note"] = f"paused: Claude usage limit, resets {llm.waiting()['until']}"
                    return "stop"
                if deep:
                    fit = {"apply": deep["score"] >= s.match.min_apply and deep.get("level") not in ("mid", "senior"),
                           "level": deep.get("level"), "fit": f"match {deep['score']}", "reason": deep.get("why", "")}
                    if not fit["apply"]:
                        if deep.get("level") in ("mid", "senior"):
                            self.db.update_job(r["id"], status=JobStatus.SKIPPED.value,
                                               blocker=f"not entry level ({deep.get('level')}): {deep.get('why', '')}"[:500])
                        bump("below_match")
                        return "next"
            elif s.fit_check and llm.configured and not deterministic:
                fit = llm.fit_check(ctx, prof)
                if llm.waiting():
                    out["note"] = f"paused: Claude usage limit, resets {llm.waiting()['until']}"
                    return "stop"
                if fit is not None and not fit["apply"]:
                    why = f"not a fit ({fit['level']} level, {fit['fit']} match): {fit['reason']}"
                    self.db.update_job(r["id"], status=JobStatus.SKIPPED.value, blocker=why[:500])
                    self.db.enqueue("job", app_id(r["id"]), {"status": "SKIPPED"})
                    self.db.log("fit", f"{app_id(r['id'])} {r['company']} | {r['title']}: skipped, {why}", job_id=r["id"])
                    bump("skipped_fit")
                    return "next"
            override = None
            from .profile.attestation import employer_policy
            known_restricted = employer_policy(r["company"], r["ats_company"] or "").mode != "assisted"
            if s.tailor_resume and prof.experience and prof.default_resume() and not known_restricted:
                try:
                    from .profile.tailor import tailored_resume
                    path, t = tailored_resume(prof, app_id(r["id"]), r["company"], r["title"],
                                              r["description"] or "", None if deterministic else llm)
                    if path:
                        override = (path, f"tailored-{t.method}:{path.name}")
                except Exception as e:
                    log.warning("tailoring failed, using base resume: %s", e)
            if llm.waiting():  # limit hit while tailoring: leave this job queued, try after reset
                out["note"] = f"paused: Claude usage limit, resets {llm.waiting()['until']}"
                return "stop"
            aid = self.db.start_attempt(r["id"], "live" if live else "dry")
            res = worker.apply(url=form_url(r), ctx=ctx, live=live,
                               on_submit_click=lambda: self.db.mark_submit_clicked(aid),
                               shot_name=f"{app_id(r['id'])}_{aid}", resume_override=override, job_id=r["id"])
            if r["ats"] == "workday" and res.status == JobStatus.CANDIDATE_ACTION and worker.workday_review_first:
                n_prep = int(self.db.get_state("workday_prepared", 0)) + 1
                self.db.set_state("workday_prepared", n_prep)
                worker.workday_review_first = max(0, s.workday_review_first - n_prep)
            self.db.finish_attempt(aid, res.status, res.reason, res.questions, res.fields, res.confirmation,
                                   res.screenshot)
            status = res.status
            if re.search(r"under maintenance", res.reason or "", re.I):
                # the whole site is down for its maintenance window: not a real try. Every job on it waits 3 hours.
                later = iso(utcnow() + timedelta(hours=3))
                self.db.x("UPDATE jobs SET status='QUALIFIED', attempts=MAX(COALESCE(attempts,1)-1,0), not_before=?, "
                          "blocker=? WHERE id=?", (later, res.reason, r["id"]))
                self.db.x("UPDATE jobs SET not_before=? WHERE status='QUALIFIED' AND ats=? AND "
                          "(not_before IS NULL OR not_before < ?)", (later, r["ats"], later))
                bump("site_maintenance")
                return "next"
            if status == JobStatus.NEEDS_REVIEW and llm.waiting():
                # the open question may only have failed because Claude hit its limit: retry after reset
                self.db.update_job(r["id"], status=JobStatus.QUALIFIED.value, blocker="waiting for Claude limit reset")
                bump("requeued_for_limit")
                return "stop"
            if status == JobStatus.FAILED_RETRYABLE and (r["attempts"] or 0) + 1 >= s.max_attempts:
                status = JobStatus.FAILED
            routed = {}
            if live:
                status, routed = self.route_attention(r, status, res.reason or "")
                if routed.get("not_before"):
                    bump("retry_later")
                elif status == JobStatus.PARKED:
                    bump("parked")
            upd = dict(status=(JobStatus.QUALIFIED.value if status == JobStatus.FAILED_RETRYABLE else status.value),
                       blocker=(res.reason if status not in (JobStatus.SUBMITTED_CONFIRMED, JobStatus.DRY_RUN_OK) else None),
                       resume_version=res.resume_version, cover_letter_generated=int(res.cover_letter_generated),
                       resume_path=str(override[0]) if override and res.provenance.get("resume", "").startswith("resume:tailored") else None,
                       application_mode=res.mode, provenance=res.provenance, intervention=res.intervention)
            if status in (JobStatus.SUBMITTED_CONFIRMED, JobStatus.SUBMISSION_UNCERTAIN):
                upd.update(applied_at=iso(utcnow()), confirmation=res.confirmation)
                if status == JobStatus.SUBMITTED_CONFIRMED and r["ats"]:
                    n = self.db.xn("UPDATE jobs SET status='QUALIFIED', blocker=NULL, not_before=NULL "
                                   "WHERE status='SKIPPED' AND ats=? AND blocker LIKE 'Not sent: % CAPTCHA%'", (r["ats"],))
                    if n:
                        self.db.log("apply", f"{r['ats']} is letting applications through again: re-queued {n}")
                with lock:
                    last_host[submit_host(r)] = time.time()
                    self.db.set_state("last_submit_by_host", dict(last_host))
            upd.update(routed)
            if fit is not None:
                upd["provenance"] = {**(res.provenance or {}), "fit": fit}
            self.db.update_job(r["id"], **upd)
            self.db.enqueue("job", app_id(r["id"]), {"status": status.value})
            if live and status in (JobStatus.SUBMITTED_CONFIRMED, JobStatus.SUBMISSION_UNCERTAIN):
                try:  # show each submission in the Sheet right away, not at the end of the cycle
                    with self._sync_lock:
                        self.sync()
                except Exception as e:
                    log.warning("sheet sync after submit failed: %s", e)
            self.db.log("apply", f"{app_id(r['id'])} {r['company']} | {r['title']}: {status.value} {res.reason}",
                        job_id=r["id"])
            bump("attempted")
            bump(status.value)
            return "done"

        def make_worker(llm):
            eng = AnswerEngine(prof, generator=llm.generate if use_ai else None,
                               classifier=llm.classify if use_ai else None,
                               chooser=llm.choose if use_ai else None,
                               legal=llm.legal_answer if use_ai else None)
            w = BrowserWorker(prof, eng, cover_letter_fn=None if deterministic else (llm.cover_letter if llm.configured else None),
                              experience_years=prof.professional_experience_years,
                              default_mode="deterministic" if deterministic else "assisted",
                              mailbox=self._mailbox(), accounts=Accounts(self.db),
                              workday_review_first=max(0, s.workday_review_first - int(self.db.get_state("workday_prepared", 0))))
            w.verify_wait = s.verification.wait_after_submit_seconds
            return w

        cap = min(limit, remaining)
        pending = list(todo)
        seen_ids = {r["id"]: time.time() for r in todo}
        busy_companies: set[str] = set()
        busy_ats: dict[str, int] = {}
        stop = threading.Event()
        last_refill = [time.time()]

        gate_at, gated = [0.0], set()

        def refill() -> None:
            """New matches scored during this cycle join the run (called with the lock held)."""
            if time.time() - last_refill[0] < 20:
                return
            last_refill[0] = time.time()
            for r in self.queue(limit=200, skip_ats=tuple(sorted(gated))):
                # jobs passed over earlier (company busy or at its daily cap) come back after 30 minutes
                if time.time() - seen_ids.get(r["id"], 0) > 1800:
                    seen_ids[r["id"]] = time.time()
                    pending.append(r)

        progress_at = [0.0]
        qualify_at = [0.0]
        qualify_lock = threading.Lock()
        idle = [time.time(), 0, 0.0]  # last time something started, attempts then, last forced scan

        def take():
            """Next job whose company no other worker is applying to right now."""
            with lock:
                if time.time() - progress_at[0] > 60:  # what the run is doing, for diagnose
                    progress_at[0] = time.time()
                    if out["attempted"] != idle[1]:
                        idle[0], idle[1] = time.time(), out["attempted"]  # keep idle[2] (last forced scan)
                    elif keep_going() and time.time() - idle[0] > 600 and time.time() - idle[2] > 900:
                        # nothing started for 10 minutes: the queue is dry or held back, so scan now instead
                        # of waiting for the next 30-minute scan
                        idle[2] = time.time()
                        self.db.set_state("next_cycle_at", iso(utcnow()))
                        self.db.log("apply", "nothing to start for 10 minutes: scanning the boards now")
                    self.db.set_state("apply_progress", {"at": iso(utcnow()), **{k: v for k, v in out.items()
                                      if isinstance(v, (int, str))}, "pending": len(pending),
                                      "busy": len(busy_companies)})
                if stop.is_set() or out["attempted"] + len(busy_companies) >= cap or stop_check() or update_pending():
                    return None
                if not pending and keep_going():
                    refill()
                per_ats = max(1, int(s.verification.per_ats_concurrent or 2))
                if time.time() - gate_at[0] > 300:  # today's allowance used: skip sites that mostly stop at a check
                    gate_at[0] = time.time()
                    gated.clear()
                    if live and self.attention_full():
                        gated.update(self.bot_check_heavy_ats())
                    if live:
                        burst = self.bot_check_burst_ats() | self.walled_ats()
                        if burst - gated:
                            self.db.log("apply", "resting " + ", ".join(sorted(burst - gated)) +
                                        " for now: most tries in the last hour hit a bot check or failed")
                        gated.update(burst)
                    if gated:  # drop paused sites from the run so they can't fill it up and stall the rest
                        pending[:] = [x for x in pending if (x["ats"] or "") not in gated]
                        if not pending and keep_going():
                            last_refill[0] = 0
                            refill()
                walls = self.walled_companies() if live else set()
                for i, r in enumerate(pending):
                    co = (r["company"] or "").lower()
                    ats = r["ats"] or ""
                    if ats and ats in gated:
                        continue
                    if (ats, (r["ats_company"] or r["company"] or "").lower().strip()) in walls:
                        continue  # a CAPTCHA at this company during the run: its other jobs wait
                    ats_cap = int((s.verification.per_ats_overrides or {}).get(ats, per_ats))
                    if co not in busy_companies and (not ats or busy_ats.get(ats, 0) < ats_cap):
                        busy_companies.add(co)
                        busy_ats[ats] = busy_ats.get(ats, 0) + 1
                        return pending.pop(i)
                if keep_going():
                    refill()  # nothing here can start now: look further down the queue (at most every 20 s)
                if not pending and keep_going() and not busy_companies and time.time() - qualify_at[0] > 900:
                    qualify_at[0] = time.time()
                    return "qualify"  # the queue is dry: score found postings now instead of waiting for a scan
                if not pending and keep_going():
                    return "wait"
                return "wait" if pending and busy_companies else None

        def run_worker(n: int) -> None:
            """One browser. If it crashes, it starts a fresh browser and carries on (a few times), so a
            single bad page or browser hiccup never leaves the run with fewer browsers."""
            for life in range(4):
                if _run_worker(n) or stop.is_set() or not keep_going():
                    return
                time.sleep(15)
                log.warning("apply worker %s restarting after a crash (restart %d)", n, life + 1)

        def _run_worker(n: int) -> bool:
            if n >= self.worker_target():
                # parked by the browser-count test: wait without a browser until it is this one's turn
                while n >= self.worker_target():
                    if stop.is_set() or not keep_going() or stop_check() or update_pending():
                        return True
                    time.sleep(20)
            return _run_worker_live(n)

        def _run_worker_live(n: int) -> bool:
            """A browser opens only when there is a job for it, and closes after 3 idle minutes, so an
            empty queue costs no browser windows, memory or CPU."""
            llm_w = llm if n == 0 else LLM()
            cm = worker = None
            idle_since = time.time()
            last_start = 0.0  # when this browser started its last real application

            def close() -> None:
                nonlocal cm, worker
                if cm is not None:
                    try:
                        cm.__exit__(None, None, None)
                    except Exception:
                        log.debug("browser close failed", exc_info=True)
                cm = worker = None

            try:
                while True:
                    if n >= self.worker_target():
                        close()
                        return _run_worker(n)  # wait (no browser) until the count allows this one again
                    pace = float(s.rate_limits.min_minutes_per_application or 0) * 60
                    wait = pace_wait(pace, last_start) if live else 0.0
                    if wait > 0:
                        # the user's pace: each browser spends at least this long per application
                        if stop.is_set() or not keep_going() or stop_check() or update_pending():
                            return True
                        # the stop checks above take time: re-read the clock so the sleep is never negative
                        time.sleep(min(5.0, pace_wait(pace, last_start)))
                        continue
                    r = take()
                    if r is None:
                        return True
                    if r == "wait":
                        if worker is not None and time.time() - idle_since > 180:
                            close()  # nothing to do for a while: give the memory back
                        time.sleep(5 if not pending else 2)
                        continue
                    if r == "qualify":
                        if qualify_lock.acquire(blocking=False):
                            try:
                                q = self.qualify(limit=300)
                                if q.get("qualified"):
                                    self.db.log("apply", f"queue was empty: qualified {q['qualified']} found postings")
                                with lock:
                                    last_refill[0] = 0
                                    refill()
                            except Exception as e:
                                log.warning("on-demand qualify failed: %s", e)
                            finally:
                                qualify_lock.release()
                        continue
                    claimed: list = []
                    try:
                        if worker is None:
                            cm = make_worker(llm_w)
                            worker = cm.__enter__()
                        from .mailbox import set_active
                        set_active(r["company"])
                        started = time.time()
                        res = apply_one(r, worker, llm_w, claimed)
                        if res == "done":
                            last_start = started
                    except Exception as e:
                        log.exception("application failed: %s", r["id"])
                        self.db.log("apply", f"{app_id(r['id'])} {r['company']}: error {e}", "warning", job_id=r["id"])
                        if worker is None:
                            raise  # the browser would not open: let the restart logic handle it
                        res = "next"
                    finally:
                        from .mailbox import set_active
                        set_active(None)
                        for jid in claimed:
                            try:
                                self.db.release(jid)
                            except Exception:
                                log.warning("could not release claim on %s", jid)
                        with lock:
                            busy_companies.discard((r["company"] or "").lower())
                            if r["ats"]:
                                busy_ats[r["ats"]] = max(0, busy_ats.get(r["ats"], 1) - 1)
                            if worker is None:
                                pending.insert(0, r)  # the browser never opened: the job goes back for the next one
                    idle_since = time.time()
                    if res == "stop":
                        stop.set()
                        return True
            except Exception as e:
                import traceback
                log.exception("apply worker %s crashed", n)
                tb = traceback.extract_tb(e.__traceback__)
                where = f" at {tb[-1].filename.rsplit(chr(92), 1)[-1].rsplit('/', 1)[-1]}:{tb[-1].lineno}" if tb else ""
                with lock:
                    out.setdefault("errors", []).append(f"{type(e).__name__}: {str(e)[:160]}{where}")
                return False
            finally:
                close()
            return True

        n_workers = max(1, int(s.rate_limits.parallel_workers or 1) if keep_going() else
                        min(int(s.rate_limits.parallel_workers or 1), len(pending)))
        threads = [threading.Thread(target=run_worker, args=(i,), name=f"apply-{i}", daemon=True) for i in range(n_workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        out["workers"] = n_workers
        return out

    def requeue_bot_checks(self, hours: Optional[float] = None, max_attempts: Optional[int] = None) -> int:
        """Bot checks are usually risk-based: the same form often goes through hours later. Applications
        stopped by one (before anything was sent) get another try, a few times at most."""
        v = self.settings.verification
        hours = v.retry_after_hours if hours is None else hours
        max_attempts = v.max_tries if max_attempts is None else max_attempts
        n = self.db.xn("UPDATE jobs SET status='QUALIFIED' WHERE status='BLOCKED' AND COALESCE(attempts,0) < ? AND "
                      "(blocker LIKE '%CAPTCHA%' OR blocker LIKE '%bot check%') AND updated_at < ?",
                      (max_attempts, iso(utcnow() - timedelta(hours=hours)))) or 0
        if n:
            self.db.log("apply", f"retrying {n} applications that hit a bot check {hours:g}+ hours ago")
        return n

    def audit_blocked(self, requeue: bool = False) -> dict:
        """Every blocked application, grouped by platform and reason, with what can be recovered:
          retry       - a CAPTCHA / bot check stopped it before anything was sent: detection is stricter now
                        and risk-based checks often don't return, so it is tried again
          other_route - the same company has an open role with a similar title on a route that isn't blocked
          account     - a Workday login / verification step (fixable in Logins or with Gmail connected)
          code_email  - a verification email that didn't arrive (retried)
          you         - needs the candidate (Finish window)
        requeue=True puts every 'retry' and 'code_email' item back in the queue now."""
        rows = self.db.q("SELECT id, company, title, ats, blocker, attempts FROM jobs WHERE status='BLOCKED' "
                         "AND duplicate_of IS NULL")
        max_tries = self.settings.verification.max_tries
        out = {"total": len(rows), "by_ats": {}, "by_company": {}, "by_reason": {}, "recoverable": {}, "items": []}
        retry_ids = []
        for r in rows:
            b = (r["blocker"] or "").lower()
            if "captcha" in b or "bot check" in b:
                kind = "retry" if (r["attempts"] or 0) < max_tries + 2 else "you"
            elif "verification code" in b or "verification email" in b:
                kind = "code_email"
            elif "workday" in b or "login" in b or "account" in b:
                kind = "account"
            else:
                kind = "you"
            alt = self.db.one("SELECT id, ats FROM jobs WHERE lower(company)=lower(?) AND id<>? AND status='QUALIFIED' "
                              "AND COALESCE(ats,'')<>COALESCE(?,'') LIMIT 1", (r["company"], r["id"], r["ats"]))
            if kind == "you" and alt:
                kind = "other_route"
            if kind in ("retry", "code_email"):
                retry_ids.append(r["id"])
            for key, val in (("by_ats", r["ats"] or "other"), ("by_company", r["company"]),
                             ("by_reason", re.sub(r"\(.*?\)", "", r["blocker"] or "")[:60].strip()), ("recoverable", kind)):
                out[key][val] = out[key].get(val, 0) + 1
            out["items"].append({"id": r["id"], "company": r["company"], "ats": r["ats"], "kind": kind,
                                 "reason": r["blocker"]})
        if requeue and retry_ids:
            # one try past the normal limit: detection changed (stricter, waits for invisible checks)
            self.db.xn(f"UPDATE jobs SET status='QUALIFIED' WHERE id IN ({','.join(str(int(i)) for i in retry_ids)})")
            self.db.log("apply", f"blocked audit: {len(retry_ids)} of {len(rows)} blocked applications re-queued")
        out["requeued"] = len(retry_ids) if requeue else 0
        return out

    def _rejected_labels(self, job_id: int) -> tuple:
        """Labels the form refused on this job's last try, so the next try can pick the next-best answer."""
        from .profile.answers import norm_q
        row = self.db.one("SELECT questions FROM attempts WHERE job_id=? AND finished_at IS NOT NULL ORDER BY id DESC "
                          "LIMIT 1", (job_id,))
        try:
            qs = json.loads(row["questions"] or "[]") if row else []
        except (TypeError, ValueError):
            return ()
        return tuple(norm_q(q.get("label", "")) for q in qs if "rejected on submit" in str(q.get("reason", "")))

    def requeue_reviews(self) -> int:
        """After the candidate answers review questions (or new rules answer them), retry those applications.
        A job already tried 5 times stays where it is: more tries only repeat the same result."""
        return self.db.xn("UPDATE jobs SET status='QUALIFIED', parked_status=NULL WHERE COALESCE(attempts, 0) < 5 AND "
                          "(status='NEEDS_REVIEW' OR (status='PARKED' AND parked_status='NEEDS_REVIEW'))") or 0

    def requeue_answerable(self) -> int:
        """Retry Needs-you jobs whose open questions the current rules and saved answers now answer
        (after an update or a new answer), without waiting for the candidate."""
        from .profile.answers import AnswerEngine, Answer as _A, Field as _F, JobContext as _C
        eng = AnswerEngine(self.store.profile())
        ids = []
        # one fresh try a day for questions the AI answers during the application (open text, a choice whose
        # options are worded differently): the check here runs without AI, so these would otherwise wait forever
        ai_ok = bool(self.settings.llm.backend != "none")
        # The AI already had its go at these questions on the last try. Retrying is worth it only when something
        # that could change its answer changed: the code (an update) or the profile / saved answers. Retrying
        # once a day regardless sent 119 jobs through 333 held tries in a week (2026-12-21).
        today = self._requeue_fingerprint(eng)
        tried = {k: v for k, v in (self.db.get_state("requeue_ai_tried", {}) or {}).items()
                 if isinstance(v, str) and len(v) > 10}  # older entries held a date: they no longer block a retry
        HARD = re.compile(r"legal|eligib|negated|eeo|salary history|clearance|disclosure|not confirmed|upload|"
                          r"transcript|signature|attestation|login|password|authori[sz]ation|non-us", re.I)
        for r in self.db.q("SELECT j.id, j.company, j.title, j.location, a.questions FROM jobs j JOIN attempts a ON "
                           "a.id=(SELECT max(id) FROM attempts WHERE job_id=j.id) WHERE COALESCE(j.attempts,0) < 12 AND "
                           "(j.status='NEEDS_REVIEW' OR (j.status='PARKED' AND j.parked_status='NEEDS_REVIEW') OR "
                           "(j.status='FAILED' AND j.blocker='tried 5 times without getting through' AND "
                           "a.status='NEEDS_REVIEW'))"):
            try:
                qs = json.loads(r["questions"] or "[]")
            except Exception:
                continue
            if not qs:
                continue
            from .profile.attestation import is_attestation_field
            att = [q for q in qs if str(q.get("reason") or "").startswith("attestation:")]
            from .profile.attestation import asks_for_no_ai
            if any(is_attestation_field(q.get("label") or "") for q in att) or \
                    any(asks_for_no_ai(q.get("label") or "") for q in qs):
                # the form asks about AI use: never answered falsely; the candidate skips these (2026-12-19)
                self.db.update_job(r["id"], status=JobStatus.SKIPPED.value, parked_status=None,
                                   blocker="employer asks about AI use in the application: skipped")
                continue
            for q in att:  # read as an attestation by an older version; now an ordinary question
                q["reason"] = "unrecognized question"
            if any(q.get("reason") for q in qs) and all(re.search(r"widget|rejected on submit|upload|cover letter|transcript|signature", q.get("reason") or "",
                             re.I) for q in qs if q.get("reason")) and \
                    (self.db.one("SELECT attempts FROM jobs WHERE id=?", (r["id"],))[0] or 0) >= 3:
                # a form the filler can't handle yet: retrying every cycle repeats it (Ideasoft, 2026-12-19). But
                # the fixes for these ship in updates (or a profile change gives a fillable answer): one try per
                # change. Without it the citizenship-country dropdown stayed in Needs you after its fix (2026-12-27)
                # (only filler problems: an upload, cover letter or transcript is the candidate's to supply)
                if all(re.search(r"widget|rejected on submit", q.get("reason") or "", re.I)
                       for q in qs if q.get("reason")) and tried.get(f"w{r['id']}") != today:
                    tried[f"w{r['id']}"] = today
                    ids.append(r["id"])
                continue
            ctx = _C(company=r["company"] or "", title=r["title"] or "", location=r["location"] or "", description="")
            ok, ai_pending = True, False
            for q in qs:
                if str(q.get("reason") or "").strip().lower() == "upload":
                    ok = False  # a document only the candidate can supply (a proposal, a work sample): no update
                    break       # or saved answer makes it, so retrying just ends in Needs you again
                if re.search(r"widget|rejected on submit|upload|cover letter|transcript|signature", q.get("reason") or "", re.I):
                    continue  # a form problem, not a missing answer: the fixes for those ship in updates
                f = _F(key=str(q.get("key") or "q"), label=q.get("label") or "", type=q.get("type") or "text",
                       required=True, options=[str(o) for o in (q.get("options") or [])])
                a = eng.resolve(f, ctx)
                if str(q.get("reason") or "").startswith("weak answer held back") and \
                        isinstance(a, _A) and a.source != "saved":
                    # the rules' answer here (a "why us" template) is the one the last try held back as weak:
                    # it only counts once the candidate saves an answer, else it waits for the AI gate below.
                    # Counting it re-queued Tailscale 12 times in a day, every try held again (2026-12-24)
                    a = None
                if not isinstance(a, _A) or a.value in (None, "", []):
                    if ai_ok and tried.get(str(r["id"])) != today and not HARD.search(
                            f"{q.get('reason') or ''} {getattr(a, 'reason', '')}"):
                        ai_pending = True  # the AI gets a go at it during the application
                        continue
                    ok = False
                    break
            if ok:
                ids.append(r["id"])
                if ai_pending:
                    tried[str(r["id"])] = today
        if tried:
            self.db.set_state("requeue_ai_tried", dict(list(tried.items())[-3000:]))
        for i in ids:
            self.db.update_job(i, status=JobStatus.QUALIFIED.value, parked_status=None)
        return len(ids)

    def _requeue_fingerprint(self, eng) -> str:
        """Code version + profile (with saved answers): what the AI's answers to open questions depend on."""
        import hashlib
        log_ = self.db.get_state("version_log") or []
        sha = (log_[-1].get("sha") if log_ and isinstance(log_[-1], dict) else "") or ""
        try:
            prof = json.dumps(eng.p.model_dump(mode="json"), sort_keys=True, default=str)
        except Exception:
            prof = ""
        return "v1:" + hashlib.sha1(f"{sha}|{prof}".encode("utf-8")).hexdigest()[:16]

    def park_over_allowance(self) -> dict:
        """Keep the best items on the candidate's list up to today's allowance and park the rest. Bot checks that
        still have a try left go back in the queue for later."""
        v = self.settings.verification
        retry = self.db.xn("UPDATE jobs SET status='QUALIFIED', not_before=? WHERE status='BLOCKED' AND "
                           "COALESCE(attempts,0) < ? AND (blocker LIKE '%CAPTCHA%' OR blocker LIKE '%bot check%')",
                           (iso(utcnow() + timedelta(hours=v.retry_after_hours)), v.max_tries)) or 0
        mx = int(self.settings.attention_daily_max or 0)
        rows = self.db.q(f"SELECT id, status FROM jobs WHERE status IN ('NEEDS_REVIEW','BLOCKED','CANDIDATE_ACTION') "
                         f"AND duplicate_of IS NULL ORDER BY {self.BEST_FIRST}")
        keep = rows[:mx] if mx else rows
        for r in rows[len(keep):]:
            self.db.update_job(r["id"], status="PARKED", parked_status=r["status"])
        with self._attention_lock:
            self.db.set_state("attention_day", {"day": self._day(), "n": len(keep)})
        out = {"retry_later": retry, "kept": len(keep), "parked": len(rows) - len(keep)}
        self.db.log("apply", f"needs-you allowance: kept {out['kept']}, parked {out['parked']}, "
                             f"{retry} bot checks retried later")
        return out

    def enable_live(self) -> None:
        s = self.settings
        s.live_mode = True
        self.store.save_settings(s)
        # jobs completed in dry run should now actually be submitted
        self.db.x("UPDATE jobs SET status='QUALIFIED' WHERE status='DRY_RUN_OK'")
        self.db.log("control", "LIVE MODE ENABLED")

    def disable_live(self) -> None:
        s = self.settings
        s.live_mode = False
        self.store.save_settings(s)
        self.db.log("control", "live mode disabled (dry run)")

    def sync(self) -> dict:
        s = self.settings
        try:
            status = self.status_rows()
        except Exception as e:
            log.warning("status rows failed: %s", e)
            status = None
        return Tracker(self.db, s.timezone, s.sheets_spreadsheet_name, status=status).sync()

    def metrics(self, hours: float = 24) -> dict:
        """Measured results for the last `hours`: sends per hour, bot-check rate per ATS, AI calls per send."""
        since = iso(utcnow() - timedelta(hours=hours))
        by_ats: dict = {}
        for r in self.db.q("SELECT COALESCE(a.ats,j.ats,'other') ats, a.status, a.reason FROM attempts a JOIN jobs j ON "
                           "j.id=a.job_id WHERE a.started_at>=? AND a.mode='live' AND a.finished_at IS NOT NULL", (since,)):
            e = by_ats.setdefault(r["ats"], {"tries": 0, "sent": 0, "bot_check": 0, "needs_you": 0})
            e["tries"] += 1
            e["sent"] += r["status"] == "SUBMITTED_CONFIRMED"
            e["bot_check"] += r["status"] == "BLOCKED" and bool(re.search(r"captcha|bot check", r["reason"] or "", re.I))
            e["needs_you"] += r["status"] == "NEEDS_REVIEW"
        sent = sum(e["sent"] for e in by_ats.values())
        last_hour = self.db.one("SELECT count(*) FROM attempts WHERE status='SUBMITTED_CONFIRMED' AND mode='live' AND "
                                "finished_at>=?", (iso(utcnow() - timedelta(hours=1)),))[0]
        recovered = self.db.one("SELECT count(*) FROM jobs WHERE confirmation LIKE '%Finish window%' AND applied_at>=?",
                                (since,))[0]
        try:
            from .usage import today
            calls = today()["day"].get("calls", 0)
        except Exception:
            calls = 0
        sent_today = self.submitted_today()
        return {"hours": hours, "sent": sent, "sent_last_hour": last_hour, "per_hour": round(sent / hours, 1),
                "by_ats": by_ats, "finished_by_you": recovered,
                "ai_calls_today": calls, "ai_calls_per_send": round(calls / sent_today, 1) if sent_today else None}

    def _needs_you_rows(self) -> list[list]:
        """What is holding applications in Needs you, most common first (for the Agent status tab)."""
        from collections import Counter
        kinds, qs = Counter(), Counter()
        for r in self.db.q("SELECT j.status, j.blocker, a.questions FROM jobs j LEFT JOIN attempts a ON a.id = "
                           "(SELECT max(id) FROM attempts WHERE job_id=j.id) WHERE j.status IN "
                           "('NEEDS_REVIEW','BLOCKED','CANDIDATE_ACTION','SUBMISSION_UNCERTAIN')"):
            kinds[{"NEEDS_REVIEW": "question", "BLOCKED": "CAPTCHA or login", "CANDIDATE_ACTION": "you submit",
                   "SUBMISSION_UNCERTAIN": "check if sent"}[r["status"]]] += 1
            if r["status"] == "NEEDS_REVIEW":
                try:
                    labels = {(q.get("label") or "")[:70] for q in json.loads(r["questions"] or "[]")}
                except Exception:
                    labels = set()
                for lab in labels or {(r["blocker"] or "other")[:70]}:
                    qs[lab] += 1
        if not kinds:
            return [["Needs you", "nothing"]]
        rows = [["Needs you", ", ".join(f"{k}: {n}" for k, n in kinds.most_common())]]
        rows += [[f"Needs you: top question {i + 1}", f"{lab} ({n})"] for i, (lab, n) in enumerate(qs.most_common(6))]
        return rows

    def status_rows(self) -> list[list]:
        """Plain-language agent status for the Sheet's "Agent status" tab (readable from a phone)."""
        from zoneinfo import ZoneInfo
        from .profile.llm import LLM, limit_state
        s = self.settings
        tz = ZoneInfo(s.timezone)

        def local(ts):
            try:
                return datetime.fromisoformat(ts).astimezone(tz).strftime("%b %d %I:%M %p")
            except Exception:
                return ts or ""
        llm = LLM(s.llm, s.api_budget.max_llm_calls_per_application)
        claude = limit_state()
        codex = limit_state("codex")
        wait = llm.waiting()
        q = self.queue(500)
        tier = current_tier(q, s.match.tiers) if s.match.enabled else None
        last = self.db.get_state("last_cycle") or {}
        note = (self.db.get_state("last_apply") or {}).get("summary") or ((last.get("summary") or {}).get("apply") or {})
        rows = [
            ["Updated", local(iso(utcnow()))],
            ["Agent", f"{self.state()}, {'live' if s.live_mode else 'dry run'}"],
            ["Sent today", f"{self.submitted_today()} (limit: {s.daily_limit if s.daily_limit > 0 else 'none'})"],
            ["Applying now?", ("PAUSED: both AI plans are out of usage until " + local(wait["until"])) if wait else
             ("PAUSED by you" if self.state() != "running" else "yes")],
            ["Claude", f"out of usage until {local(claude['until'])}" if claude else
             ("ready" if llm.backend is not None else "not set up")],
            ["ChatGPT backup", "not set up (install Codex and run `codex login`)" if llm.fallback is None and s.llm.fallback == "codex"
             else (f"out of usage until {local(codex['until'])}" if codex else ("ready" if llm.fallback else "off"))],
            ["Current phase", f"{tier:g}+ matches" if tier else "no matches waiting above the floor"],
            ["Waiting in queue", str(len(q))],
            ["Scored below the floor", str(self.db.one(
                "SELECT count(*) FROM jobs WHERE status='QUALIFIED' AND duplicate_of IS NULL AND "
                "json_extract(match_detail,'$.deep.score') < ?", (s.match.min_apply,))[0])
             + f" (floor {s.match.min_apply:g}; not sent)"],
            ["Not scored yet", str(self.db.one(
                "SELECT count(*) FROM jobs WHERE status='QUALIFIED' AND duplicate_of IS NULL AND "
                "json_extract(match_detail,'$.deep') IS NULL")[0])],
            ["Last scan", local(last.get("at")) + (f": {note.get('attempted', 0)} attempted"
                                                  + (f", {note['note']}" if note.get("note") else "")
                                                  + (f", error: {note['error']}" if note.get("error") else ""))],
        ]
        rows += self._needs_you_rows()
        try:
            m = self.metrics()
            rows.append(["Sent last 24 h / last hour", f"{m['sent']} / {m['sent_last_hour']}"])
            rows.append(["AI calls per sent application (today)", str(m["ai_calls_per_send"] or "-")])
            for ats, e in sorted(m["by_ats"].items(), key=lambda x: -x[1]["tries"]):
                rows.append([f"{ats} (24 h)", f"{e['tries']} tries, {e['sent']} sent, {e['bot_check']} bot checks "
                             f"({round(100 * e['bot_check'] / e['tries']) if e['tries'] else 0}%), {e['needs_you']} need you"])
        except Exception as e:
            log.warning("metrics failed: %s", e)
        for r in self.db.q("SELECT ts, message FROM events WHERE level IN ('warning','error') ORDER BY id DESC LIMIT 5"):
            rows.append([f"Problem at {local(r['ts'])}", (r["message"] or "")[:300]])
        return rows

    # ------------------------------------------------------------------ resume match
    def applied_to_company_before(self, company: str, job_id: int) -> bool:
        """Sent an application to this company before (any role), or interviewed there."""
        co = (company or "").lower()
        if self.db.one("SELECT 1 FROM jobs WHERE lower(company)=? AND id<>? AND status IN "
                       "('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN') LIMIT 1", (co, job_id)):
            return True
        return any((i.get("company") or "").lower() == co for i in self.interviews())

    def interviews(self) -> list[dict]:
        return [dict(r) for r in self.db.q("SELECT * FROM interviews ORDER BY COALESCE(interview_date, created_at) DESC")]

    def _boosts(self) -> dict:
        ins = self.db.get_state("targeting_insights") or {}
        good = {i["company"].lower() for i in self.interviews()
                if (i.get("outcome") or "").lower() not in ("ghosted", "no response")}
        return {"title_keywords": ins.get("title_keywords", []), "companies": good}

    def _deep_match(self, r, prof, llm, detail: dict) -> Optional[dict]:
        from .profile.llm import _facts
        from .qualify.match import DEEP_SCHEMA, deep_prompt, parse_deep
        iv, ins = self.interviews(), self.db.get_state("targeting_insights")
        prompt = lambda compact: deep_prompt(_facts(prof, compact), r["company"], r["title"], r["location"] or "",
                                             (r["description"] or "")[:2500 if compact else 9000],
                                             iv[:8] if compact else iv, ins)  # compact: fits the local model's context
        d = parse_deep(llm.call(prompt, max_tokens=1500, effort="medium", schema=DEEP_SCHEMA, task="deep_match"))
        if d:
            detail = {**detail, "deep": d}
            self.db.update_job(r["id"], match_score=d["score"], match_detail=detail)
        return d

    def _sync_resume(self):
        """Roles, bullets and summary read from the default resume itself, once per resume (also for one
        uploaded before this existed). Returns the updated profile, or None when nothing changed."""
        import hashlib
        prof = self.store.profile()
        rsig = hashlib.sha1((prof.resume_text or "").encode()).hexdigest()
        if not prof.resume_text or self.db.get_state("parsed_resume_sig") == rsig:
            return None
        from .profile.resume import apply_sections
        changed = apply_sections(prof, prof.resume_text)
        if changed:
            prof.pending_resume_additions = ""
            self.store.save_profile(prof)
            self.db.log("match", "read roles, bullets and summary from the current resume")
        self.db.set_state("parsed_resume_sig", rsig)
        return prof if changed else None

    def match_jobs(self, limit: Optional[int] = None) -> dict:
        """Score qualified jobs against the resume: quick score for all, Claude for the promising ones."""
        from .qualify.match import quick_match
        s = self.settings
        if not s.match.enabled:
            return {}
        prof = self.store.profile()
        import hashlib
        prof = self._sync_resume() or prof
        sig = hashlib.sha1(((prof.resume_text or "") + "|" + (prof.pending_resume_additions or "")).encode()).hexdigest()
        if self.db.get_state("match_resume_sig") != sig:
            # a new resume (or new planned additions): every queued job is matched again against it
            if self.db.get_state("match_resume_sig"):
                self.db.x("UPDATE jobs SET match_detail=NULL, match_score=NULL WHERE status='QUALIFIED'")
                self.db.log("match", "resume changed: queued jobs are matched again")
            self.db.set_state("match_resume_sig", sig)
        if prof.pending_resume_additions:
            prof = prof.model_copy(update={"resume_text": (prof.resume_text or "") + "\n\nPLANNED ADDITIONS (on the next "
                                           "resume version):\n" + prof.pending_resume_additions})
        llm = LLM(s.llm, s.api_budget.max_llm_calls_per_application)
        use_llm = llm.configured and s.application_mode != "deterministic" and not llm.waiting()
        boosts = self._boosts()
        out = {"quick": 0, "deep": 0, "90plus": 0}
        rows = self.db.q("SELECT * FROM jobs WHERE status='QUALIFIED' AND duplicate_of IS NULL AND match_detail IS NULL "
                         "ORDER BY score DESC LIMIT 2000")
        for r in rows:
            sd = json.loads(r["score_detail"] or "{}")
            lvl = 1.0 if (r["seniority"] or "") == "entry" else 0.75
            q = quick_match(prof, r["title"], r["description"] or "", lvl, {**boosts, "company": r["company"]})
            self.db.update_job(r["id"], match_score=q.score, match_detail={"quick": q.to_dict()})
            out["quick"] += 1
        if use_llm:
            budget = limit if limit is not None else s.match.per_cycle
            cands = self.db.q("SELECT * FROM jobs WHERE status='QUALIFIED' AND duplicate_of IS NULL "
                              "AND json_extract(match_detail,'$.deep') IS NULL AND match_score >= ? "
                              "ORDER BY COALESCE(geo_priority, 9), match_score DESC LIMIT ?",
                              (s.match.quick_min_for_deep, budget))
            for r in cands:
                llm.begin_application()
                d = self._deep_match(r, prof, llm, json.loads(r["match_detail"] or "{}"))
                if llm.waiting():
                    break
                if d:
                    out["deep"] += 1
                    out["90plus"] += d["score"] >= 90
        if out["deep"]:
            self.db.log("match", f"resume match: {out['deep']} read by Claude, {out['90plus']} scored 90+")
            try:
                self.refresh_insights()
            except Exception as e:
                log.warning("insights failed: %s", e)
        return out

    def refresh_insights(self, force: bool = False) -> Optional[dict]:
        """What the 90+ roles have in common; fed back into ranking (title keywords) and search."""
        from .profile.llm import _facts
        from .qualify.match import INSIGHT_SCHEMA, insight_prompt, term_lift
        rows = [dict(r) | {"detail": json.loads(r["match_detail"] or "{}")} for r in self.db.q(
            "SELECT id, company, title, match_score, match_detail FROM jobs WHERE json_extract(match_detail,'$.deep') "
            "IS NOT NULL ORDER BY match_score DESC LIMIT 400")]
        top = [r for r in rows if r["match_score"] >= 90]
        prev = self.db.get_state("targeting_insights") or {}
        if not force and (len(top) < 3 or len(top) - prev.get("based_on", 0) < 5):
            return prev or None
        low = [r for r in rows if r["match_score"] < 70]
        flat = lambda rs: [{"company": r["company"], "title": r["title"], "deep": r["detail"].get("deep"),
                            "quick": r["detail"].get("quick", {})} for r in rs]
        lift = term_lift(flat(top), flat(low))
        s = self.settings
        llm = LLM(s.llm, s.api_budget.max_llm_calls_per_application)
        data = {}
        if llm.configured:
            llm.begin_application()
            out = llm.call(insight_prompt(_facts(self.store.profile()), flat(top), flat(low), self.interviews(), lift),
                           max_tokens=2500, effort="medium", schema=INSIGHT_SCHEMA, task="insights")
            try:
                data = json.loads(out or "{}")
            except json.JSONDecodeError:
                data = {}
        data.update({"lift": lift, "based_on": len(top), "updated_at": iso(utcnow())})
        self.db.set_state("targeting_insights", data)
        self.db.log("match", f"targeting insights updated from {len(top)} roles scoring 90+")
        return data

    def confirm_by_email(self) -> int:
        """Applications sent without a confirmation page: look for the employer's receipt email."""
        mb = self._mailbox()
        if not mb:
            return 0
        n = 0
        for r in self.db.q("SELECT * FROM jobs WHERE status='SUBMISSION_UNCERTAIN' AND applied_at>=?",
                           (iso(utcnow() - timedelta(days=4)),)):
            try:
                since = parse_iso(r["applied_at"]) - timedelta(minutes=10)
                hit = mb.find_verification(site=form_url(r), company=r["company"], since=since, want="receipt")
            except Exception as e:
                log.info("receipt lookup failed: %s", type(e).__name__)
                continue
            if hit:
                self.db.update_job(r["id"], status=JobStatus.SUBMITTED_CONFIRMED.value, blocker=None,
                                   confirmation=f"email from {hit['from']}: {hit['receipt'][:120]}")
                self.db.enqueue("job", app_id(r["id"]), {"status": "SUBMITTED_CONFIRMED"})
                self.db.log("apply", f"{app_id(r['id'])} {r['company']}: confirmed by receipt email", job_id=r["id"])
                n += 1
        return n

    # ------------------------------------------------------------------ one full cycle
    def _migrate_settings(self) -> None:
        """One-time changes to saved settings that the user asked for after their file was written."""
        if not self.db.get_state("min_apply_80", False):
            st = self.store.settings()
            if st.match.min_apply >= 90:  # old default; the user asked for 80 on 2026-12-10
                st.match.min_apply = 80
                self.store.save_settings(st)
            self.db.set_state("min_apply_80", True)
        prof = self.store.profile()
        import yaml as _yaml
        from .config import TEMPLATE_DIR
        tmpl = (_yaml.safe_load((TEMPLATE_DIR / "candidate_profile.template.yaml").read_text(encoding="utf-8"))
                or {}).get("disclosures") or {}
        missing = {k: v for k, v in tmpl.items() if k not in prof.disclosures}
        if missing:  # new confirm-once questions show up in the dashboard's Profile tab
            prof.disclosures.update(missing)
            self.store.save_profile(prof)
        ce = prof.disclosures.get("clearance_eligible") or {}
        ce_now = bool(ce.get("confirmed") and ce.get("answer") is True)
        if ce_now != bool(self.db.get_state("clearance_eligible_seen", False)):
            # the candidate confirmed (or withdrew) clearance eligibility: re-check those postings
            n = self.db.xn("UPDATE jobs SET status='DISCOVERED' WHERE status='REJECTED' AND blocker LIKE "
                          "'%security clearance required%' AND duplicate_of IS NULL") or 0
            self.db.log("qualify", f"clearance eligibility changed: re-checking {n} postings")
            self.db.set_state("clearance_eligible_seen", ce_now)
        if not self.db.get_state("age_is_order_only", False):
            st = self.store.settings()  # posting age orders the queue, it never filters (user, 2026-12-11)
            st.freshness.max_age_days = 365
            st.freshness.process_older = True
            st.freshness.tiers_hours = [24, 168, 720]
            g = st.sources.get("google_jobs")
            if g is not None and g.options.get("max_pages", 1) > 1:
                g.options["max_pages"] = 1
            self.store.save_settings(st)
            last = self.db.get_state("source_last_run", {})
            last.pop("workday", None)  # fetch older Workday postings on the next scan
            self.db.set_state("source_last_run", last)
            self.db.set_state("age_is_order_only", True)
        if not self.db.get_state("google_broad_1211", False):
            st = self.store.settings()  # Google Jobs: more searches, pages and roles, sized to the account's quota
            g = st.sources.get("google_jobs")
            if g is not None:
                for k in ("max_pages", "queries_per_run", "queries", "locations", "min_interval_minutes"):
                    g.options.pop(k, None)
                g.options["max_pages"] = 3
                self.store.save_settings(st)
            self.db.set_state("google_broad_1211", True)
        if not self.db.get_state("attention_1211", False):
            st = self.store.settings()  # the user: at most 10 items a day should need them (2026-12-11)
            if st.verification.max_tries > 2:
                st.verification.max_tries = 2
            self.store.save_settings(st)
            self.db.set_state("attention_1211", self.park_over_allowance())
        if self.db.get_state("per_company_5", False) and not self.db.get_state("per_company_back_3", False):
            st = self.store.settings()  # the user keeps 3 a day per company (2026-12-11): undo the raise to 5
            if st.rate_limits.per_company_daily == 5:
                st.rate_limits.per_company_daily = 3
                self.store.save_settings(st)
            self.db.set_state("per_company_back_3", True)
        if not self.db.get_state("legal_ai_1211", False):
            # eligibility answers from confirmed facts, citizenship follow-ups, About me: retry what waited on you
            self.db.set_state("legal_ai_1211", {"requeued": self.requeue_reviews()})
        if not self.db.get_state("attention_off_1211", False):
            st = self.store.settings()  # the user: 10 a day is a goal, not a cap; never hold anything back
            st.attention_daily_max = 0
            self.store.save_settings(st)
            self.db.set_state("attention_off_1211", {"released": self.release_parked()})
        if not self.db.get_state("browsers_16", False):
            st = self.store.settings()  # the user asked for 12, then 16 browsers (2026-12-11)
            if st.rate_limits.parallel_workers < 16:
                st.rate_limits.parallel_workers = 16
                self.store.save_settings(st)
            self.db.set_state("browsers_16", True)
        if not self.db.get_state("captcha_retire_1212", False):
            # CAPTCHA-blocked applications left the candidate's list: walled sites are retried once they open
            # up; others get one more try now
            walled = self.bot_check_heavy_ats()
            moved = requeued = 0
            for r in self.db.q("SELECT id, ats FROM jobs WHERE status='BLOCKED' AND "
                               "(blocker LIKE '%CAPTCHA%' OR blocker LIKE '%bot check%')"):
                if (r["ats"] or "") in walled:
                    self.db.update_job(r["id"], status=JobStatus.SKIPPED.value,
                                       blocker=self.CAPTCHA_NOTE.format(ats=r["ats"]))
                    moved += 1
                else:
                    self.db.update_job(r["id"], status=JobStatus.QUALIFIED.value, not_before=None)
                    requeued += 1
            self.db.set_state("captcha_retire_1212", {"skipped": moved, "requeued": requeued})
        if not self.db.get_state("per_company_off_1212", False):
            st = self.store.settings()  # the user (2026-12-12): no per-company limit; never the same role twice
            st.rate_limits.per_company_daily = 0
            st.rate_limits.per_company_total = 0
            self.store.save_settings(st)
            self.db.set_state("per_company_off_1212", True)
        if not self.db.get_state("gentle_sites_1212", False):
            st = self.store.settings()  # fewer, more spaced submissions on the sites that showed CAPTCHAs
            st.verification.per_ats_overrides = {**(st.verification.per_ats_overrides or {}), "ashby": 1, "lever": 1}
            self.store.save_settings(st)
            self.db.set_state("gentle_sites_1212", True)
        if not self.db.get_state("fixed_16_1212", False):
            st = self.store.settings()  # the user (2026-12-12): always 16 browsers, no 4/8/16 test
            st.rate_limits.adaptive_workers = False
            st.rate_limits.parallel_workers = 16
            self.store.save_settings(st)
            self.db.set_state("worker_bench", {})
            self.db.set_state("fixed_16_1212", True)
        if not self.db.get_state("reviews_1212b", False):
            # country of residence and "how have you used AI" questions are answered now: retry what waited on you
            self.db.set_state("reviews_1212b", {"requeued": self.requeue_reviews()})
        if not self.db.get_state("ai_calls_60", False):
            st = self.store.settings()  # long forms ran out of AI calls (15) and sent the rest to Needs you
            if st.api_budget.max_llm_calls_per_application < 60:
                st.api_budget.max_llm_calls_per_application = 60
                self.store.save_settings(st)
            self.db.set_state("ai_calls_60", True)
            self.db.xn("UPDATE jobs SET status='QUALIFIED' WHERE status='NEEDS_REVIEW'")
        if not self.db.get_state("blocked_audit_1211", False):
            # stricter CAPTCHA detection shipped: re-run every application a bot check stopped
            a = self.audit_blocked(requeue=True)
            self.db.set_state("blocked_audit_1211", {k: a[k] for k in ("total", "by_ats", "recoverable", "requeued")})
        if not self.db.get_state("tiers_to_30", False):
            st = self.store.settings()
            if st.match.min_apply >= 40:  # bulk: keep stepping down past 50 when the queue runs dry (2026-12-11)
                st.match.min_apply = 30
                st.match.tiers = [90, 80, 75, 70, 65, 60, 55, 50, 45, 40, 35, 30]
                self.store.save_settings(st)
            self.db.set_state("tiers_to_30", True)
        if not self.db.get_state("scan_every_30", False):
            st = self.store.settings()
            st.scan_interval_minutes = 30  # the user: rescan every board every 30 minutes (2026-12-11)
            self.store.save_settings(st)
            self.db.set_state("scan_every_30", True)
        if not self.db.get_state("area_order_1211", False):
            st = self.store.settings()
            apply_area_order(st)
            self.store.save_settings(st)
            self.db.set_state("area_order_1211", True)
        if not self.db.get_state("any_workplace", False):
            st = self.store.settings()  # the user takes onsite, hybrid and remote alike (2026-12-11)
            st.location.accept_onsite = st.location.accept_hybrid = st.location.remote.enabled = True
            self.store.save_settings(st)
            self.db.set_state("any_workplace", True)
        if not self.db.get_state("requeue_reviews_1211c", False):
            n = self.db.xn("UPDATE jobs SET status='QUALIFIED' WHERE status='NEEDS_REVIEW'") or 0
            self.db.log("apply", f"retrying {n} applications from Needs you with the new answer rules")
            self.db.set_state("requeue_reviews_1211c", True)
            self.db.set_state("requeue_reviews_1211b", True)
            self.db.set_state("requeue_reviews_1211", True)
        if not self.db.get_state("requeue_reviews_1211b", False):
            # graduation / still-a-student / affiliation rules and the AI fallback for typed answers: retry the pile
            n = self.db.xn("UPDATE jobs SET status='QUALIFIED' WHERE status='NEEDS_REVIEW'") or 0
            self.db.log("apply", f"retrying {n} applications from Needs you with the new answer rules")
            self.db.set_state("requeue_reviews_1211b", True)
            self.db.set_state("requeue_reviews_1211", True)
        if not self.db.get_state("requeue_reviews_1211", False):
            # new rules answer current company/title, race, disability and open-ended questions: retry the review pile
            self.db.x("UPDATE jobs SET status='QUALIFIED' WHERE status='NEEDS_REVIEW'")
            self.db.set_state("requeue_reviews_1211", True)
        if not self.db.get_state("requeue_code_blocks", False):
            # codes that "did not arrive" while several browsers ran at once: the mail filter was too strict
            self.db.x("UPDATE jobs SET status='QUALIFIED', blocker=NULL WHERE status='BLOCKED' AND "
                      "(blocker LIKE '%verification code but it did not arrive%' OR blocker LIKE '%verification email did not arrive%')")
            self.db.set_state("requeue_code_blocks", True)
        if not self.db.get_state("older_postings_ok", False):
            st = self.store.settings()
            st.freshness.process_older = True  # older postings are kept, ranked after fresh ones (user, 2026-12-10)
            self.store.save_settings(st)
            self.db.set_state("older_postings_ok", True)
        if not self.db.get_state("tiers_to_50", False):
            st = self.store.settings()
            if st.match.min_apply >= 65:  # the user wants bulk: keep stepping down to 50 when the queue runs dry
                st.match.min_apply = 50
                st.match.tiers = [90, 80, 75, 70, 65, 60, 55, 50]
                self.store.save_settings(st)
            self.db.set_state("tiers_to_50", True)
        if not self.db.get_state("no_daily_cap", False):
            st = self.store.settings()
            st.daily_limit = 0  # the user asked for no daily cap (2026-12-10)
            self.store.save_settings(st)
            self.db.set_state("no_daily_cap", True)
        if not self.db.get_state("match_tiers", False):
            st = self.store.settings()
            if st.match.min_apply >= 80:  # the user asked for phases 90 -> 80 -> 75 -> ... instead of one cutoff
                st.match.min_apply = 65
                st.match.tiers = [90, 80, 75, 70, 65]
                self.store.save_settings(st)
            self.db.set_state("match_tiers", True)
        if not self.db.get_state("workday_autosubmit", False):
            st = self.store.settings()
            st.workday_review_first = 0  # the user asked the agent to submit Workday applications itself
            self.store.save_settings(st)
            self.db.set_state("workday_autosubmit", True)

    def cycle(self, stop_check=lambda: False, apply: bool = True) -> dict:
        """Apply from the queue right away while new postings are fetched, checked and scored alongside,
        so applications never wait for a full scan of every job board."""
        try:
            self._migrate_settings()
        except Exception:
            log.exception("settings migration failed")
        import traceback
        out: dict = {"phase_errors": []}

        def phase_error(phase: str, e: Exception) -> None:
            """A failing phase no longer stops the rest of the cycle, but the on-call agent still sees it."""
            out["phase_errors"].append({"phase": phase, "error": f"{type(e).__name__}: {e}"[:600],
                                        "traceback": traceback.format_exc()[-6000:]})
            self.db.log("scheduler", f"{phase} failed: {e}", "error")
        try:  # local and quick: re-checks after rule updates. One bad posting must not stop the scan below
            out["qualify_existing"] = self.qualify()
        except Exception as e:
            log.exception("re-checking queued jobs failed")
            phase_error("re-checking queued jobs", e)
            out["qualify_existing"] = {"error": str(e)[:200]}
        try:
            out["released_to_you"] = self.release_parked()
        except Exception as e:
            log.warning("releasing parked items failed: %s", e)
        try:
            out["bot_check_retries"] = self.requeue_bot_checks()
        except Exception as e:
            log.warning("bot-check retry failed: %s", e)
        s = self.settings
        applier = None
        scanning = threading.Event()
        scanning.set()
        if apply and not stop_check():
            per_cycle = 25 * max(1, int(s.rate_limits.parallel_workers or 1))
            if s.daily_limit > 0:
                per_cycle = max(1, min(per_cycle, s.daily_limit))

            def apply_phase():
                try:
                    out["apply"] = self.run_applications(per_cycle, stop_check=stop_check, keep_going=scanning.is_set)
                except Exception as e:
                    log.exception("apply phase failed")
                    out["apply"] = {"error": str(e)[:300]}
            applier = threading.Thread(target=apply_phase, name="apply-phase", daemon=True)
            applier.start()
        try:
            out["discover"] = self.discover()
            out["qualify"] = self.qualify()
        except Exception as e:
            log.exception("discovery failed")
            out["discover_error"] = str(e)[:200]
            phase_error("discovery", e)
        try:
            out["reroute"] = self.reroute_walled()
        except Exception as e:
            log.warning("looking for other forms failed: %s", e)
        try:
            out["match"] = self.match_jobs()
        except Exception as e:
            log.exception("resume match failed")
            out["match"] = {"error": str(e)[:200]}
            phase_error("resume match", e)
        scanning.clear()  # workers finish what is queued, then the cycle ends
        if applier is not None:
            applier.join()
        try:
            out["confirmed_by_email"] = self.confirm_by_email()
        except Exception as e:
            log.warning("confirm_by_email failed: %s", e)
        out["sync"] = self.sync()
        summary = {**out, "phase_errors": [{k: v for k, v in e.items() if k != "traceback"} for e in out["phase_errors"]]}
        self.db.set_state("last_cycle", {"at": iso(utcnow()), "summary": json.loads(json.dumps(summary, default=str))})
        return out
