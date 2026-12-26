"""Active blockages, found from what the agent records. Read-only: fixing is agent.py's job.

Each finding has a stable ``key`` (kind + error signature) so the on-call agent can tell a blockage that
persists across checks from a new one, and an ``escalate`` flag: True when the cause is probably in the
code (an exception), False when it is the outside world (CAPTCHA walls, usage limits) that no code change
would clear.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from ..db import iso, parse_iso
from ..models import utcnow
from .errors import signature


@dataclass
class Finding:
    kind: str  # cycle_failures | apply_loop_failures | scan_stale | idle_browsers | resting_pileup | error_burst
    key: str
    summary: str
    escalate: bool = False
    persist_checks: int = 3  # checks in a row (about check_minutes apart) before escalating to a code fix
    detail: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"kind": self.kind, "key": self.key, "summary": self.summary, "escalate": self.escalate,
                "detail": self.detail}


def _age_min(ts: Optional[str], now: datetime) -> Optional[float]:
    t = parse_iso(ts) if ts else None
    return None if t is None else (now - t).total_seconds() / 60


def cycle_failures(p, now: datetime) -> Optional[Finding]:
    """The scan cycle raised the same way twice or more since it last finished: scans and scoring are down."""
    h = p.db.get_state("cycle_health") or {}
    n = int(h.get("failures") or 0)
    if n < 2:
        return None
    err = str(h.get("error") or "")
    return Finding("cycle_failures", "cycle_failures:" + signature(err),
                   f"the scan cycle failed {n} times in a row since {h.get('first_failed_at')}: {err[:200]}",
                   escalate=True, persist_checks=2,
                   detail={"failures": n, "error": err, "traceback": h.get("traceback", ""),
                           "first_failed_at": h.get("first_failed_at"), "last_failed_at": h.get("last_failed_at")})


def apply_loop_failures(p, now: datetime) -> Optional[Finding]:
    h = p.db.get_state("apply_loop_health") or {}
    n = int(h.get("failures") or 0)
    if n < 3:
        return None
    err = str(h.get("error") or "")
    return Finding("apply_loop_failures", "apply_loop_failures:" + signature(err),
                   f"the apply loop crashed {n} times in a row: {err[:200]}", escalate=True, persist_checks=2,
                   detail={"failures": n, "error": err, "traceback": h.get("traceback", "")})


def scan_stale(p, now: datetime) -> Optional[Finding]:
    """No scan finished for more than two intervals (and a quarter hour): new postings are not coming in."""
    if p.state() != "running" or p.killed():  # (while paused the loop scans without recording a cycle)
        return None
    interval = max(5, int(p.settings.scan_interval_minutes or 30))
    last = (p.db.get_state("last_cycle") or {}).get("at")
    age = _age_min(last, now)
    if age is None:
        return None  # never scanned yet: a fresh install, the first cycle is running
    if age <= 2 * interval + 15:
        return None
    failing = int((p.db.get_state("cycle_health") or {}).get("failures") or 0) >= 2
    # failing cycles are their own finding (with the traceback); a stale scan with no failure = a hang
    return Finding("scan_stale", "scan_stale", f"the last finished scan was {int(age)} minutes ago "
                   f"(every {interval} minutes is normal)", escalate=not failing, persist_checks=4,
                   detail={"last_cycle_at": last, "minutes": int(age), "cycle_failing": failing})


def _resting(p) -> set[str]:
    if not p.settings.live_mode:
        return set()  # dry runs never rest a site
    try:
        return set(p.resting_ats())
    except Exception:
        return set()


def idle_browsers(p, now: datetime, idle_minutes: int, up_since: Optional[datetime] = None,
                  resting: Optional[set] = None) -> Optional[Finding]:
    """Jobs are ready to start on sites that are not resting, yet no browser started anything for a while."""
    from ..pipeline import update_pending
    from ..profile.llm import LLM
    if p.state() != "running" or p.killed() or update_pending():
        return None
    try:
        if LLM().waiting():
            return None  # waiting for an AI usage limit reset is on purpose
    except Exception:
        pass
    s = p.settings
    if s.live_mode and s.daily_limit > 0 and p.submitted_today() >= s.daily_limit:
        return None
    resting = _resting(p) if resting is None else resting
    startable = p.queue(limit=20, skip_ats=tuple(sorted(resting)))
    if not startable:
        return None
    if up_since and (now - up_since) < timedelta(minutes=idle_minutes):
        return None  # just started: browsers are still opening
    running = p.db.one("SELECT count(*), max(started_at) FROM attempts WHERE finished_at IS NULL")
    if running and running[0] and (_age_min(running[1], now) or 0) < idle_minutes:
        return None
    last = p.db.one("SELECT max(started_at) FROM attempts")[0]
    age = _age_min(last, now)
    if age is not None and age < idle_minutes:
        return None
    prog = p.db.get_state("apply_progress") or {}
    return Finding("idle_browsers", "idle_browsers",
                   f"{len(startable)}+ jobs are ready but no browser started one for "
                   f"{'ever' if age is None else str(int(age)) + ' minutes'}",
                   escalate=True, persist_checks=3,
                   detail={"ready_sample": [f"{r['ats'] or '-'} | {r['company']} | {(r['title'] or '')[:60]}"
                                            for r in startable[:5]],
                           "last_attempt_started": last, "apply_progress": prog,
                           "resting_sites": sorted(resting)})


def resting_pileup(p, now: datetime, resting: Optional[set] = None) -> Optional[Finding]:
    """Every ready job is on a site that is resting (bot checks or errors), so the browsers have nothing to do.
    When the rest comes from failures (exceptions, form errors) rather than CAPTCHAs it is probably our bug."""
    if p.state() != "running" or p.killed():
        return None
    resting = _resting(p) if resting is None else resting
    if not resting:
        return None
    held = p.queue(limit=2000)
    if not held:
        return None
    free = [r for r in held if (r["ats"] or "") not in resting]
    behind = len(held) - len(free)
    # 12-13 evening: 287 of 290 ready jobs on Ashby while it rested, and the browsers sat idle
    if free and not (len(held) >= 20 and behind >= 0.9 * len(held)):
        return None
    since = iso(now - timedelta(hours=2))
    sites, failing = {}, []
    for ats in sorted(resting):
        rows = p.db.q("SELECT a.status, a.reason FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE "
                      "COALESCE(j.ats,'')=? AND a.finished_at IS NOT NULL AND a.started_at>=? ORDER BY a.id DESC LIMIT 30",
                      (ats, since))
        bot = sum(1 for r in rows if re.search(r"captcha|bot check", r["reason"] or "", re.I))
        failed = [r for r in rows if r["status"] in ("FAILED", "FAILED_RETRYABLE")]
        reasons: dict[str, int] = {}
        for r in failed:
            k = (r["reason"] or "")[:160]
            reasons[k] = reasons.get(k, 0) + 1
        sites[ats] = {"tries_2h": len(rows), "bot_checks": bot, "failed": len(failed),
                      "top_failures": sorted(reasons.items(), key=lambda kv: -kv[1])[:5]}
        if rows and len(failed) * 2 >= len(rows):
            failing.append(ats)
    return Finding("resting_pileup", "resting_pileup:" + ",".join(sorted(resting)),
                   f"{behind} of {len(held)} ready jobs wait on resting sites ({', '.join(sorted(resting))})"
                   + (f"; {', '.join(failing)} rest because applications there fail, not because of CAPTCHAs"
                      if failing else ""),
                   escalate=bool(failing), persist_checks=3,
                   detail={"sites": sites, "ready": len(held), "behind_resting": behind, "free": len(free)})


def send_gap(p, now: datetime, hours: float = 1) -> Optional[Finding]:
    """Nothing sent for 1+ hour while the agent runs: say why and heal (2026-12-16, D: 'anytime there's over an hour
    without a send should be a giant red flag'). Past 2 hours the on-call fixer is called in to find the cause."""
    if p.state() != "running" or p.killed() or not p.settings.live_mode:
        return None
    last = p.db.one("SELECT max(applied_at) FROM jobs WHERE status IN ('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN')")[0]
    age = _age_min(last, now)
    if age is not None and age < hours * 60:
        return None
    up = p.db.one("SELECT max(ts) FROM events WHERE kind='control' AND message LIKE '%-> running%'")[0]
    if up and (_age_min(up, now) or 0) < hours * 60:
        return None  # the agent was started or resumed recently
    resting = _resting(p)
    try:
        walls = p.walled_companies()
    except Exception:
        walls = set()
    ready = p.queue(limit=2000)
    free = [r for r in ready if (r["ats"] or "") not in resting]
    tries = p.db.q("SELECT a.status, a.reason FROM attempts a WHERE a.mode='live' AND a.started_at>=?",
                   (iso(now - timedelta(hours=hours)),))
    out: dict[str, int] = {}
    for r in tries:
        k = "CAPTCHA" if re.search(r"captcha|bot check", r["reason"] or "", re.I) else r["status"]
        out[k] = out.get(k, 0) + 1
    last_scan = (p.db.get_state("last_cycle") or {}).get("at")
    since = iso(now - timedelta(hours=hours))
    new_postings = p.db.one("SELECT count(*) FROM jobs WHERE first_seen_at>=?", (since,))[0]
    new_ready = p.db.one("SELECT count(*) FROM jobs WHERE first_seen_at>=? AND status NOT IN "
                         "('REJECTED','DUPLICATE','SKIPPED','UNSUPPORTED')", (since,))[0]
    # The data explains the gap when the browsers have nothing they may start and every try ended at a CAPTCHA
    # (or there were none). Ready jobs the browsers could start, or tries that ended some other way (questions,
    # errors, a form that would not submit), are not explained: Claude Code looks for the cause, every hour the
    # gap lasts (D, 2026-12-26: 'the 1 hour rule ... should never not be happening').
    other = {k: v for k, v in out.items() if k not in ("CAPTCHA", "CLOSED")}
    unexplained = bool(free) or bool(other)
    why = (f"nothing sent for {'ever' if age is None else str(int(age // 60)) + 'h' + str(int(age % 60)).zfill(2)}: "
           f"{len(free)} ready jobs the browsers can start, {len(ready) - len(free)} on resting sites "
           f"({', '.join(sorted(resting)) or 'none'}), {len(walls)} companies always show a CAPTCHA; "
           f"last {int(hours)}h of tries: {', '.join(f'{k} {v}' for k, v in sorted(out.items(), key=lambda kv: -kv[1])) or 'none'}; "
           f"last full scan {_age_min(last_scan, now) and int(_age_min(last_scan, now))} min ago; "
           f"new postings in the last {int(hours)}h: {new_postings} found, {new_ready} past the filters")
    why += ("; not explained by the data, so Claude Code investigates" if unexplained else
            "; explained by the data (nothing the browsers may start, tries only hit CAPTCHAs)")
    return Finding("send_gap", "send_gap:unexplained" if unexplained else "send_gap", why,
                   escalate=unexplained, persist_checks=1,
                   detail={"ready_free": len(free), "ready_resting": len(ready) - len(free), "tries": out,
                           "resting": sorted(resting), "walled_companies": len(walls), "last_scan": last_scan,
                           "new_postings": new_postings, "new_past_filters": new_ready})


SKIP_BURST = re.compile(r"^(cycle failed|apply loop failed|watchdog|on-call)", re.I)


def error_bursts(p, now: datetime, minutes: int = 60, at_least: int = 5) -> list[Finding]:
    """The same error logged again and again in the last hour (by any part of the agent)."""
    rows = p.db.q("SELECT kind, message FROM events WHERE level='error' AND ts>=? AND kind NOT IN ('oncall','watchdog')",
                  (iso(now - timedelta(minutes=minutes)),))
    groups: dict[str, list] = {}
    for r in rows:
        msg = r["message"] or ""
        if SKIP_BURST.search(msg):
            continue
        groups.setdefault(f"{r['kind']}:{signature(msg)}", []).append(msg)
    out = []
    for sig, msgs in groups.items():
        if len(msgs) >= at_least:
            out.append(Finding("error_burst", "error_burst:" + sig,
                               f"the same error {len(msgs)} times in the last {minutes} minutes: {msgs[0][:200]}",
                               escalate=True, persist_checks=3, detail={"count": len(msgs), "examples": msgs[:3]}))
    return sorted(out, key=lambda f: -f.detail["count"])[:3]


def run(p, idle_minutes: int = 15, up_since: Optional[datetime] = None, now: Optional[datetime] = None) -> list[Finding]:
    now = now or utcnow()
    out: list[Finding] = []
    resting = _resting(p)
    for fn in (lambda: cycle_failures(p, now), lambda: apply_loop_failures(p, now), lambda: scan_stale(p, now),
               lambda: idle_browsers(p, now, idle_minutes, up_since, resting), lambda: resting_pileup(p, now, resting),
               lambda: send_gap(p, now)):
        try:
            f = fn()
        except Exception as e:  # a detector must never stop the others
            f = Finding("detector_error", "detector_error:" + signature(str(e)), f"a check failed: {e}")
        if f:
            out.append(f)
    try:
        out += error_bursts(p, now)
    except Exception:
        pass
    return out
