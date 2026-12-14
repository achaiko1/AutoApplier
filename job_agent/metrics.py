"""Per-platform performance numbers: what actually gets through, where time and browsers go.

Counters that are not in the attempts table (duplicates prevented, rate-limit responses) are kept in
the state table per day, for the last 7 days.
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

from .db import iso, parse_iso

_lock = threading.Lock()
KEY = "platform_counters"


def _day(dt: datetime | None = None) -> str:
    return (dt or datetime.now(timezone.utc)).strftime("%Y-%m-%d")


def count(db, platform: str, what: str, n: int = 1) -> None:
    """Add to a per-day counter, e.g. count(db, 'greenhouse', 'duplicates_prevented')."""
    if not n:
        return
    with _lock:
        data = db.get_state(KEY, {}) or {}
        keep = {_day(datetime.now(timezone.utc) - timedelta(days=i)) for i in range(7)}
        data = {d: v for d, v in data.items() if d in keep}
        p = data.setdefault(_day(), {}).setdefault(platform or "other", {})
        p[what] = int(p.get(what, 0)) + n
        db.set_state(KEY, data)


def _counters(db, since: datetime) -> dict:
    out: dict = {}
    for d, plats in (db.get_state(KEY, {}) or {}).items():
        if d >= _day(since):
            for plat, vals in plats.items():
                tgt = out.setdefault(plat, {})
                for k, v in vals.items():
                    tgt[k] = tgt.get(k, 0) + int(v)
    return out


def platform_metrics(db, hours: float = 24, workers: int = 16) -> dict:
    """Numbers by platform (ATS) for the last `hours`."""
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)
    rows = db.q("SELECT COALESCE(NULLIF(COALESCE(a.ats,j.ats),''),'other') plat, a.status, a.reason, a.started_at, a.finished_at "
                "FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.mode='live' AND a.started_at>=?", (iso(since),))
    plats: dict = {}
    busy_total = 0.0
    for r in rows:
        m = plats.setdefault(r["plat"], {"tries": 0, "sent": 0, "uncertain": 0, "captcha": 0, "needs_you": 0,
                                         "errors": 0, "_secs": 0.0, "_done": 0})
        m["tries"] += 1
        st, why = r["status"], (r["reason"] or "").lower()
        if st == "SUBMITTED_CONFIRMED":
            m["sent"] += 1
        elif st == "SUBMISSION_UNCERTAIN":
            m["uncertain"] += 1
        elif st == "BLOCKED" and ("captcha" in why or "bot check" in why):
            m["captcha"] += 1
        elif st in ("NEEDS_REVIEW", "CANDIDATE_ACTION", "BLOCKED"):
            m["needs_you"] += 1
        elif st in ("FAILED", "FAILED_RETRYABLE"):
            m["errors"] += 1
        a, b = parse_iso(r["started_at"]), parse_iso(r["finished_at"])
        if a and b and b >= a:
            secs = (b - a).total_seconds()
            m["_secs"] += secs
            m["_done"] += 1
            busy_total += secs
    extra = _counters(db, since)
    out = {}
    for plat in sorted(set(plats) | set(extra)):
        m = plats.get(plat, {"tries": 0, "sent": 0, "uncertain": 0, "captcha": 0, "needs_you": 0, "errors": 0,
                             "_secs": 0.0, "_done": 0})
        out[plat] = {
            "tries": m["tries"], "sent": m["sent"], "sent_per_hour": round(m["sent"] / hours, 2),
            "uncertain": m["uncertain"], "captcha": m["captcha"],
            "captcha_rate": round(m["captcha"] / m["tries"], 2) if m["tries"] else None,
            "needs_you": m["needs_you"], "errors": m["errors"],
            "avg_minutes": round(m["_secs"] / m["_done"] / 60, 1) if m["_done"] else None,
            "duplicates_prevented": extra.get(plat, {}).get("duplicates_prevented", 0),
            "rate_limited": extra.get(plat, {}).get("rate_limited", 0),
        }
    sent = sum(v["sent"] for v in out.values())
    return {"hours": hours, "platforms": out,
            "total": {"sent": sent, "sent_per_hour": round(sent / hours, 2),
                      "tries": sum(v["tries"] for v in out.values()),
                      "captcha": sum(v["captcha"] for v in out.values()),
                      "browser_utilization": round(min(1.0, busy_total / (max(1, workers) * hours * 3600)), 3)}}


def format_table(m: dict) -> str:
    lines = [f"  last {m['hours']:g}h: {m['total']['sent']} sent ({m['total']['sent_per_hour']}/h), "
             f"{m['total']['tries']} tries, {m['total']['captcha']} CAPTCHAs, "
             f"browsers busy {int(100 * m['total']['browser_utilization'])}% of the time",
             f"  {'platform':<16}{'tries':>6}{'sent':>6}{'/h':>6}{'captcha':>9}{'needs you':>11}{'avg min':>9}"
             f"{'dupes':>7}{'429s':>6}"]
    for plat, v in sorted(m["platforms"].items(), key=lambda kv: -kv[1]["tries"]):
        cr = f"{int(100 * v['captcha_rate'])}%" if v["captcha_rate"] is not None else "-"
        lines.append(f"  {plat[:15]:<16}{v['tries']:>6}{v['sent']:>6}{v['sent_per_hour']:>6}{cr:>9}"
                     f"{v['needs_you']:>11}{(v['avg_minutes'] if v['avg_minutes'] is not None else '-'):>9}"
                     f"{v['duplicates_prevented']:>7}{v['rate_limited']:>6}")
    return "\n".join(lines)
