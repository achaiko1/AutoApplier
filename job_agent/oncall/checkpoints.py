"""Version checkpoints: how well each installed version of the agent applies, and a rollback when a new one is
clearly worse than the last good one.

* Every time the agent starts, the code version it runs (git commit) is recorded with the time.
* Every few hours (``oncall.checkpoint_every_minutes``) a checkpoint stores each recent version's numbers from
  its own live applications: success rate, sends per hour, error rate and, for information only, CAPTCHA rate.
* Regression = the running version, with enough of its own data, is worse than the previous version that had
  enough data, by a margin that is both large and statistically clear (one-sided two-proportion test):
    - success rate (sent / tries that were not stopped by a CAPTCHA) down by a quarter and 8+ points, or
    - error rate (failed / tries) up by 10+ points.
  CAPTCHAs are kept out of the decision on purpose: they mostly depend on the sites, not on the code.
* Then ``fixer.run_rollback`` puts the code back to the good version through the same CI path, with a write-up
  of which change most likely caused it (docs/regressions/), which later fixes are shown so it isn't repeated.
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timedelta
from typing import Optional

from ..db import iso, parse_iso
from ..models import utcnow

KEY_LOG = "version_log"
KEY_CHECKPOINTS = "version_checkpoints"


def record_start(db, sha: str, subject: str = "", now: Optional[datetime] = None) -> None:
    """The agent started on version ``sha`` (only recorded when it differs from the last one)."""
    if not sha:
        return
    log = db.get_state(KEY_LOG) or []
    if log and log[-1]["sha"] == sha:
        return
    log.append({"sha": sha, "at": iso(now or utcnow()), "subject": subject[:120]})
    db.set_state(KEY_LOG, log[-200:])


def windows(db, now: Optional[datetime] = None, days: float = 7) -> list[dict]:
    """[{sha, start, end}] for each version run in the last ``days``, oldest first. A version that ran twice
    (rolled back to) gets one entry per stretch."""
    now = now or utcnow()
    log = db.get_state(KEY_LOG) or []
    out = []
    for i, e in enumerate(log):
        start = parse_iso(e["at"])
        end = parse_iso(log[i + 1]["at"]) if i + 1 < len(log) else now
        if start and end and end > now - timedelta(days=days):
            out.append({"sha": e["sha"], "subject": e.get("subject", ""), "start": max(start, now - timedelta(days=days)),
                        "end": end})
    return out


def stats(db, wins: list[dict]) -> dict:
    """Live application numbers for one version over its stretches."""
    tries = sent = captcha = errors = 0
    hours = 0.0
    for w in wins:
        hours += (w["end"] - w["start"]).total_seconds() / 3600
        for r in db.q("SELECT status, reason FROM attempts WHERE mode='live' AND finished_at IS NOT NULL "
                      "AND started_at>=? AND started_at<?", (iso(w["start"]), iso(w["end"]))):
            tries += 1
            st, why = r["status"], (r["reason"] or "")
            if st in ("SUBMITTED_CONFIRMED", "SUBMISSION_UNCERTAIN"):
                sent += 1
            elif st == "BLOCKED" and re.search(r"captcha|bot check", why, re.I):
                captcha += 1
            elif st in ("FAILED", "FAILED_RETRYABLE"):
                errors += 1
    eligible = tries - captcha
    return {"hours": round(hours, 2), "tries": tries, "sent": sent, "eligible": eligible,
            "success_rate": round(sent / eligible, 3) if eligible else None,
            "error_rate": round(errors / tries, 3) if tries else None, "errors": errors,
            "captcha_rate": round(captcha / tries, 3) if tries else None, "captcha": captcha,
            "sent_per_hour": round(sent / hours, 2) if hours > 0 else None}


def by_version(db, now: Optional[datetime] = None, days: float = 7) -> list[dict]:
    """Each version's numbers, oldest first: [{sha, subject, first_start, last_end, **stats}]."""
    groups: dict[str, list] = {}
    order: list[str] = []
    for w in windows(db, now, days):
        if w["sha"] not in groups:
            order.append(w["sha"])
        groups.setdefault(w["sha"], []).append(w)
    out = []
    for sha in order:
        ws = groups[sha]
        out.append({"sha": sha, "subject": ws[0]["subject"], "first_start": iso(ws[0]["start"]),
                    "last_end": iso(ws[-1]["end"]), **stats(db, ws)})
    return out


def _z_worse(p_base: float, n_base: int, p_new: float, n_new: int) -> float:
    """One-sided z: how clearly p_new is below p_base (larger = clearer)."""
    pool = (p_base * n_base + p_new * n_new) / (n_base + n_new)
    se = math.sqrt(max(pool * (1 - pool), 1e-9) * (1 / n_base + 1 / n_new))
    return (p_base - p_new) / se


def compare(new: dict, base: dict, z_needed: float = 2.33) -> list[str]:
    """Why ``new`` is clearly worse than ``base`` (empty = it isn't). Never because of CAPTCHAs."""
    why = []
    if new["success_rate"] is not None and base["success_rate"] is not None and new["eligible"] and base["eligible"]:
        drop = base["success_rate"] - new["success_rate"]
        if drop >= 0.08 and drop >= 0.25 * base["success_rate"] and \
                _z_worse(base["success_rate"], base["eligible"], new["success_rate"], new["eligible"]) >= z_needed:
            why.append(f"success rate {int(100 * new['success_rate'])}% vs {int(100 * base['success_rate'])}% "
                       f"({new['sent']} of {new['eligible']} vs {base['sent']} of {base['eligible']})")
    if new["error_rate"] is not None and base["error_rate"] is not None:
        rise = new["error_rate"] - base["error_rate"]
        if rise >= 0.10 and _z_worse(1 - base["error_rate"], base["tries"], 1 - new["error_rate"], new["tries"]) >= z_needed:
            why.append(f"errors on {int(100 * new['error_rate'])}% of tries vs {int(100 * base['error_rate'])}% "
                       f"({new['errors']} of {new['tries']} vs {base['errors']} of {base['tries']})")
    return why


def enough(v: dict, min_tries: int, min_hours: float) -> bool:
    return v["tries"] >= min_tries and v["hours"] >= min_hours


def regression(db, current_sha: str, oc, now: Optional[datetime] = None, bad: tuple = ()) -> Optional[dict]:
    """{"good": sha, "bad": sha, "reasons": [...], "new": stats, "base": stats} when the running version is
    clearly worse than the last version before it that had enough data (and was not itself a known regression)."""
    vs = by_version(db, now, days=3)
    cur = next((v for v in vs if v["sha"] == current_sha), None)
    if not cur or not enough(cur, oc.rollback_min_tries, oc.rollback_min_hours):
        return None
    idx = max(i for i, v in enumerate(vs) if v["sha"] == current_sha)
    base = next((v for v in reversed(vs[:idx]) if v["sha"] != current_sha and v["sha"] not in bad
                 and enough(v, oc.rollback_min_tries, oc.rollback_min_hours)), None)
    if not base:
        return None
    reasons = compare(cur, base)
    return {"good": base["sha"], "bad": current_sha, "reasons": reasons, "new": cur, "base": base} if reasons else None


def checkpoint(db, current_sha: str, now: Optional[datetime] = None) -> dict:
    """Store this moment's numbers for every recent version (kept 14 days)."""
    now = now or utcnow()
    vs = by_version(db, now, days=3)
    cp = {"at": iso(now), "running": current_sha, "versions": vs[-8:]}
    hist = [c for c in (db.get_state(KEY_CHECKPOINTS) or [])
            if (parse_iso(c.get("at")) or now) > now - timedelta(days=14)]
    hist.append(cp)
    db.set_state(KEY_CHECKPOINTS, hist[-120:])
    return cp


def due(db, every_minutes: int, now: Optional[datetime] = None) -> bool:
    hist = db.get_state(KEY_CHECKPOINTS) or []
    last = parse_iso(hist[-1]["at"]) if hist else None
    return last is None or (now or utcnow()) - last >= timedelta(minutes=max(15, every_minutes))


def format_table(vs: list[dict], running: str = "") -> str:
    lines = [f"  {'version':<10}{'since':<18}{'hours':>6}{'tries':>7}{'sent':>6}{'success':>9}{'sent/h':>8}"
             f"{'errors':>8}{'captcha':>9}"]
    pct = lambda x: "-" if x is None else f"{int(100 * x)}%"
    for v in vs:
        mark = "*" if v["sha"] == running else " "
        lines.append(f" {mark}{v['sha'][:8]:<10}{v['first_start'][5:16]:<18}{v['hours']:>6}{v['tries']:>7}"
                     f"{v['sent']:>6}{pct(v['success_rate']):>9}{(v['sent_per_hour'] or 0):>8}"
                     f"{pct(v['error_rate']):>8}{pct(v['captcha_rate']):>9}  {v['subject'][:50]}")
    return "\n".join(lines)
