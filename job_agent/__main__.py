"""Command line interface:  python -m job_agent <command>

  serve                  dashboard + continuous scheduler (the normal way to run it)
  setup                  one-time onboarding questionnaire (missing facts and disclosures)
  resume add FILE        upload a resume version (PDF/DOCX/TXT)
  discover [--source X]  run discovery once
  qualify                qualify discovered jobs
  run [--dry-run|--live] [--limit N]   process the application queue once
  sync                   mirror the tracker to Google Sheets (or CSV)
  review                 list applications waiting on an answer from you
  status                 counts and recent activity
  start | pause | stop   control the continuous scheduler
  live on|off            enable/disable real submissions
  sources [--markdown]   list every source and its integration status
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from pathlib import Path

from .config import ConfigStore, data_dir, load_dotenv


def _setup_logging() -> None:
    from logging.handlers import RotatingFileHandler
    handlers: list[logging.Handler] = [RotatingFileHandler(data_dir() / "logs" / "job_agent.log", maxBytes=5_000_000,
                                                           backupCount=5, encoding="utf-8")]
    if sys.stderr is not None:  # pythonw.exe (Windows background start) has no console
        handlers.append(logging.StreamHandler())
    from .redact import RedactFilter, scrub_logs
    scrub_logs(data_dir() / "logs")
    for h in handlers:
        h.addFilter(RedactFilter())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", handlers=handlers)
    for noisy in ("httpx", "httpcore"):  # request lines carry API keys in the URL
        logging.getLogger(noisy).setLevel(logging.WARNING)


def cmd_setup(store: ConfigStore) -> None:
    p = store.profile()
    print("One-time setup. Press Enter to keep the current value. Answers are stored only in data/.")
    for attr, q in [("first_name", "First name"), ("last_name", "Last name"), ("email", "Email"), ("phone", "Phone"),
                    ("city", "City you live in now"), ("state", "State (2 letters)"), ("postal_code", "ZIP code"),
                    ("linkedin", "LinkedIn URL"), ("github", "GitHub URL"), ("website", "Portfolio URL")]:
        cur = getattr(p, attr)
        v = input(f"{q} [{cur}]: ").strip()
        if v:
            setattr(p, attr, v)
    yn = lambda s: {"y": True, "yes": True, "n": False, "no": False}.get(s.strip().lower())
    for attr, q in [("over_18", "Are you at least 18? (y/n)")]:
        if getattr(p, attr) is None:
            v = yn(input(q + " "))
            if v is not None:
                setattr(p, attr, v)
    if p.professional_experience_years is None:
        v = input("Years of full-time professional experience (e.g. 0, 0.5, 1): ").strip()
        if v:
            p.professional_experience_years = float(v)
    for key, d in p.disclosures.items():
        if d.get("confirmed"):
            continue
        v = input(f"{d.get('question', key)} (y/n, Enter to skip): ").strip().lower()
        if v in ("y", "yes", "n", "no"):
            d["answer"] = v.startswith("y")
            d["confirmed"] = True
    store.save_profile(p)
    print("Saved to", store.profile_path)


def cmd_sources(markdown: bool) -> None:
    from .sources.catalog import CATALOG
    from .sources import REGISTRY
    if markdown:
        print("| Source | Category | Status | Adapter | Applications | Notes |\n|---|---|---|---|---|---|")
        for c in CATALOG:
            print(f"| {c['name']} | {c['cat']} | {c['status']} | {c['adapter']} | {c['submit']} | {c['limit']} |")
        return
    for sid, cls in REGISTRY.items():
        print(f"{sid:18} {cls.name}  needs={','.join(cls.requires_env) or '-'}")


def _ensure_streams() -> None:
    """pythonw.exe (the Windows background start) has no console: sys.stdout/stderr are None,
    which crashes libraries that write to them or call isatty(). Send them to a log file."""
    if sys.stdout is None or sys.stderr is None:
        fh = open(data_dir() / "logs" / "console.log", "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = fh
        if sys.stderr is None:
            sys.stderr = fh


def finish_list(p):
    """Applications a site stopped with a bot check, newest first, with the link and the resume the agent made."""
    import html as _h
    from .config import data_dir
    rows = p.db.q("SELECT id, company, title, ats, COALESCE(NULLIF(apply_url,''), url) link, resume_path, updated_at FROM jobs "
                  "WHERE status='BLOCKED' AND (blocker LIKE '%CAPTCHA%' OR blocker LIKE '%bot check%') "
                  "ORDER BY updated_at DESC")
    items = []
    for r in rows:
        res = f' &middot; resume: <code>{_h.escape(r["resume_path"])}</code>' if r["resume_path"] else ""
        items.append(f'<li><a href="{_h.escape(r["link"] or "")}" target="_blank">{_h.escape(r["company"] or "")} '
                     f'&mdash; {_h.escape(r["title"] or "")}</a> <small>({_h.escape(r["ats"] or "-")}){res}</small></li>')
    out = data_dir() / "exports" / "finish_by_hand.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("<!doctype html><meta charset=utf-8><title>Finish by hand</title>"
                   "<style>body{font:15px system-ui;margin:2em;max-width:900px}li{margin:.5em 0}</style>"
                   f"<h1>Finish by hand ({len(rows)})</h1><p>These sites showed a CAPTCHA after the agent filled the "
                   "form. Open each, fill it in and submit yourself. Newest first.</p><ol>" + "".join(items) + "</ol>",
                   encoding="utf-8")
    return out


def health(p, stale_minutes: int = 45) -> tuple[int, str]:
    """0 = fine (or stopped/paused on purpose), 3 = running but the apply loop has not reported for a long time.

    The in-process watchdog restarts a stalled apply loop after 15-30 minutes, so a heartbeat older than
    45 minutes means the whole process is stuck and needs restarting from outside."""
    import datetime as dt
    from .db import parse_iso
    state = p.state()
    if state != "running" or p.killed():
        return 0, f"agent is {state}; nothing to check"
    now = dt.datetime.now(dt.timezone.utc)
    beats = []
    for key in ("apply_progress", "watchdog"):
        v = p.db.get_state(key) or {}
        t = parse_iso(v.get("at")) if isinstance(v, dict) else None
        if t:
            beats.append(t)
    if not beats:
        return 0, "no heartbeat recorded yet"
    age = (now - max(beats)).total_seconds() / 60
    if age > stale_minutes:
        return 3, f"stuck: no heartbeat for {int(age)} minutes"
    return 0, f"ok: last heartbeat {int(age)} minutes ago"


def cmd_oncall(a) -> int:
    from .oncall import fixer
    if a.action == "fix":
        if not a.incident:
            print("usage: python -m job_agent oncall fix data/oncall/incidents/<id>.json"); return 2
        res = fixer.run_fix(a.incident)
        print(json.dumps(res, indent=1, default=str)); return 0 if res.get("outcome") in ("shipped", "newer_version") else 1
    if a.action == "rollback":
        res = fixer.run_rollback(a.incident)
        print(json.dumps(res, indent=1, default=str)); return 0 if res.get("outcome") == "rolled_back" else 1
    if a.action == "revert":
        res = fixer.run_revert(a.reason)
        print(json.dumps(res, indent=1, default=str)); return 0 if res.get("outcome") == "reverted" else 1
    if a.action == "doctor":
        return oncall_doctor()
    from .db import DB
    from .pipeline import Pipeline
    p = Pipeline(db=DB())
    if a.action == "report":  # the periodic report, right now (also notifies if something is wrong)
        from .oncall import detect, report
        rep = report.make_report(p, detect.run(p, p.settings.oncall.idle_minutes), p.settings.oncall)
        print(f"{rep['status'].upper()}: {rep['headline']}")
        for i in rep.get("issues", []):
            print(f"  - {i['issue']}" + ("  (likely code bug)" if i.get("likely_code_bug") else ""))
        print("full report:", rep["file"])
        return 0
    if a.action == "versions":  # each installed version's numbers (the * one is running)
        from .oncall import checkpoints
        print("Live applications by code version, last 3 days (success = sent / tries not stopped by a CAPTCHA):")
        print(checkpoints.format_table(checkpoints.by_version(p.db, days=3), fixer.git_head()))
        reg = checkpoints.regression(p.db, fixer.git_head(), p.settings.oncall)
        print("\nregression: " + ("; ".join(reg["reasons"]) + f" (vs {reg['good'][:8]})" if reg else "none"))
        return 0
    if a.action == "check":  # what the detectors see right now; fixes nothing
        from .oncall import detect
        fs = detect.run(p, p.settings.oncall.idle_minutes)
        for f in fs:
            print(f"- [{f.kind}{' -> code fix if it persists' if f.escalate else ''}] {f.summary}")
        print("no blockages found" if not fs else "")
        return 0
    print("last check:", json.dumps(p.db.get_state("oncall") or {}, indent=1, default=str)[:4000])
    print("last notice:", json.dumps(p.db.get_state("oncall_notice") or {}, default=str))
    print("fix on probation:", json.dumps(fixer.active(), default=str))
    for e in fixer.history()[-10:]:
        print(f"  {e.get('at')} {e.get('action')} {e.get('outcome')} {e.get('key', '')[:80]}")
    return 0


def oncall_doctor() -> int:
    """Can the on-call agent fix and ship on this computer? Checks every prerequisite."""
    from .config import REPO_ROOT
    from .oncall import fixer
    from .profile.llm import _cli_launcher
    s = ConfigStore().settings()
    ok = True

    def line(good: bool, text: str, fix: str = "") -> None:
        nonlocal ok
        ok = ok and good
        print(("  ok   " if good else "  FIX  ") + text + ("" if good or not fix else f"\n         -> {fix}"))
    print("On-call agent prerequisites")
    line(s.oncall.enabled, "on-call checks are on", "set oncall.enabled: true in data/settings.yaml")
    line(s.oncall.auto_fix, "automatic code fixes are on", "set oncall.auto_fix: true")
    line(bool(_cli_launcher(s.llm.cli_path)), "Claude Code is installed", "irm https://claude.ai/install.ps1 | iex, then run claude once")
    rc, out = fixer.git("rev-parse", "--is-inside-work-tree")
    line(rc == 0, "the code folder is a git checkout", "reinstall from git (see README)")
    rc, out = fixer.git("ls-remote", "origin", "refs/heads/main", timeout=60)
    line(rc == 0, "can read origin/main", out.strip()[-200:])
    rc, out = fixer.git("push", "--dry-run", "origin", "HEAD:refs/heads/oncall/doctor-check", timeout=120)
    line(rc == 0, "can push oncall/ branches (git sign-in works without a prompt)",
         "run once in this folder: git push --dry-run origin HEAD:refs/heads/oncall/doctor-check, and sign in")
    line((REPO_ROOT / ".github" / "workflows" / "oncall-ship.yml").exists(), "the CI workflow that merges fixes is present")
    if os.name == "nt":
        rc, out = fixer.run(["schtasks", "/Query", "/TN", "JobAgentUpdate"], REPO_ROOT, 30)
        line(rc == 0, "the JobAgentUpdate task exists (installs fixes)", "powershell -File scripts\\install-updater.ps1")
    print("ready" if ok else "not ready: fix the lines marked FIX")
    return 0 if ok else 1


def cmd_diagnose() -> None:
    """What the agent is doing right now. Read-only: safe while the agent runs."""
    import sqlite3
    import datetime as dt
    from .config import data_dir
    path = data_dir() / "job_agent.db"
    c = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
    c.row_factory = sqlite3.Row
    now = dt.datetime.now(dt.timezone.utc)

    def ago(ts):
        try:
            return f"{int((now - dt.datetime.fromisoformat(ts)).total_seconds() // 60)} min ago"
        except Exception:
            return str(ts)

    import json as _j
    print("== Agent ==")
    try:
        st = dict(c.execute("SELECT key, value FROM state WHERE key IN ('run_state','last_apply','apply_progress','next_cycle_at','watchdog')"))
        for k, v in st.items():
            print(f"  {k}: {v[:300]}")
    except Exception as e:
        print(f"  state unreadable: {e}")
    try:
        if (ConfigStore().root / "KILL").exists():
            print("  KILL switch file present: applying is stopped")
        if (data_dir() / "update.drain").exists():
            print("  update.drain present: the updater asked to pause new applications")
    except Exception:
        pass
    try:  # written every 5 minutes by the keep-alive task (Windows)
        tj = _j.loads((data_dir() / "logs" / "tasks.json").read_text(encoding="utf-8-sig"))
        print("  scheduled tasks (" + ago(tj.pop("at", "")) + "): " + ", ".join(f"{k} {v}" for k, v in tj.items()))
    except Exception:
        pass
    for name, f in (("Claude", "llm_limit.json"), ("ChatGPT/Codex", "llm_limit_codex.json")):
        try:
            lim = _j.loads((data_dir() / f).read_text(encoding="utf-8"))
            if dt.datetime.fromisoformat(lim["until"]) > now:
                print(f"  {name} paused until {lim['until']}: {str(lim.get('reason', ''))[:200]}")
            else:
                print(f"  {name}: available")
        except FileNotFoundError:
            print(f"  {name}: available")
        except Exception as e:
            print(f"  {name}: {e}")
    print()
    print("== Being filled in right now ==")
    rows = c.execute("SELECT a.started_at, j.company, j.title FROM attempts a JOIN jobs j ON j.id=a.job_id "
                     "WHERE a.finished_at IS NULL ORDER BY a.id DESC LIMIT 8").fetchall()
    for r in rows:
        print(f"  started {ago(r['started_at'])}: {r['company']} | {(r['title'] or '')[:60]}")
    if not rows:
        print("  nothing")
    print("\n== Last 20 results ==")
    for r in c.execute("SELECT a.finished_at, a.status, a.reason, j.company FROM attempts a JOIN jobs j ON j.id=a.job_id "
                       "WHERE a.finished_at IS NOT NULL ORDER BY a.id DESC LIMIT 20"):
        print(f"  {ago(r['finished_at'])}: {r['status']} | {r['company']} | {(r['reason'] or '')[:110]}")
    print("\n== Jobs by status ==")
    for r in c.execute("SELECT status, count(*) n FROM jobs WHERE duplicate_of IS NULL GROUP BY status ORDER BY n DESC"):
        print(f"  {r['status']}: {r['n']}")
    import json as _json
    from collections import Counter
    try:
        floor = ConfigStore().settings().match.min_apply
    except Exception:
        floor = 50
    q = c.execute("SELECT "
                  "sum(json_extract(match_detail,'$.deep.score') >= ?), "
                  "sum(json_extract(match_detail,'$.deep') IS NULL), "
                  "sum(json_extract(match_detail,'$.deep.score') < ?) "
                  "FROM jobs WHERE status='QUALIFIED' AND duplicate_of IS NULL", (floor, floor)).fetchone()
    print(f"\n== Queue ==\n  ready to send (scored {floor:g}+): {q[0] or 0}\n  not scored yet (scored just before "
          f"applying): {q[1] or 0}\n  scored below {floor:g} (not sent): {q[2] or 0}")
    try:  # why ready jobs aren't starting
        st = ConfigStore().settings()
        now_iso = now.isoformat(timespec="seconds")
        why = Counter()
        sample = []
        try:  # sites resting after CAPTCHAs or errors (the browsers skip them for now)
            from .pipeline import Pipeline as _P
            _pp = _P()
            resting = _pp.walled_ats() | _pp.bot_check_burst_ats()
            walls = {f"{a}|{c}" for a, c in _pp.walled_companies()}
        except Exception:
            resting, walls = set(), set()
        if resting:
            print("  sites resting (CAPTCHAs or errors; one test try every 3 hours): " + ", ".join(sorted(resting)))
        if walls:
            print(f"  {len(walls)} companies always show a CAPTCHA: their jobs skip the browsers (Finish all in Needs you "
                  "opens them for you); each gets one new try a week")
        for r in c.execute("SELECT id, company, ats_company, title, ats, attempts, not_before, "
                           "json_extract(match_detail,'$.deep.score') ds, json_extract(match_detail,'$.deep.level') lvl "
                           "FROM jobs WHERE status='QUALIFIED' AND duplicate_of IS NULL AND "
                           "(json_extract(match_detail,'$.deep') IS NULL OR json_extract(match_detail,'$.deep.score') >= ?)",
                           (floor,)):
            per_co = c.execute("SELECT count(*) FROM jobs WHERE lower(company)=lower(?) AND status IN "
                               "('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN') AND applied_at>=?",
                               (r["company"], (now - dt.timedelta(hours=24)).isoformat(timespec="seconds"))).fetchone()[0]
            if r["not_before"] and r["not_before"] > now_iso:
                why["retry later (after a bot check or form error)"] += 1
            elif c.execute("SELECT count(*) FROM jobs WHERE lower(trim(company))=lower(trim(?)) AND status IN "
                           "('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN')", (r["company"],)).fetchone()[0] \
                    >= (getattr(st.rate_limits, "per_company_total", 0) or 10 ** 6):
                why[f"company already has {st.rate_limits.per_company_total} applications"] += 1
            elif st.rate_limits.per_company_daily and per_co >= st.rate_limits.per_company_daily:
                why[f"company already got {st.rate_limits.per_company_daily} today"] += 1
            elif (st.rate_limits.company_cooldown_after or 0) > 0 and c.execute(
                    "SELECT count(*) FROM jobs WHERE lower(trim(company))=lower(trim(?)) AND status IN "
                    "('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN') AND applied_at>=?",
                    (r["company"], (now - dt.timedelta(days=st.rate_limits.company_cooldown_days or 7)).isoformat(
                        timespec="seconds"))).fetchone()[0] >= st.rate_limits.company_cooldown_after:
                why[f"company resting a week ({st.rate_limits.company_cooldown_after}+ sent)"] += 1
            elif r["lvl"] in ("mid", "senior"):
                why["judged not entry level"] += 1
            elif f"{r['ats'] or ''}|{(r['ats_company'] or r['company'] or '').strip().lower()}" in walls:
                why["company always shows a CAPTCHA"] += 1
            elif (r["ats"] or "") in resting:
                why[f"site resting ({r['ats']})"] += 1
            else:
                why["should start"] += 1
                if len(sample) < 8:
                    sample.append(f"    {r['ats'] or '-'} | {r['company']} | {r['title'][:50]} | tries {r['attempts'] or 0}")
        print("  why ready jobs wait: " + (", ".join(f"{k}: {v}" for k, v in why.most_common()) or "none"))
        print("\n".join(sample))
    except Exception as e:
        print(f"  queue check failed: {e}")
    qs, why = Counter(), {}
    for r in c.execute("SELECT a.questions FROM jobs j JOIN attempts a ON a.id=(SELECT max(id) FROM attempts WHERE "
                       "job_id=j.id) WHERE j.status='NEEDS_REVIEW'"):
        for x in _json.loads(r[0] or "[]"):
            lab = (x.get("label") or "")[:90]
            qs[lab] += 1
            why[lab] = x.get("reason") or ""
    if qs:
        print("\n== Questions holding Needs you ==")
        for lab, n in qs.most_common(25):
            print(f"  {n} x {lab}   [{why[lab][:60]}]")
    try:
        from .db import DB as _DB
        from .metrics import format_table, platform_metrics
        _st = ConfigStore().settings()
        print("\n== By platform (last 24 hours) ==")
        print(format_table(platform_metrics(_DB(), 24, _st.rate_limits.parallel_workers)))
        _b = _j.loads(c.execute("SELECT value FROM state WHERE key='worker_bench'").fetchone()[0] or "{}") \
            if c.execute("SELECT 1 FROM state WHERE key='worker_bench'").fetchone() else {}
        if _b:
            print(f"  browser-count test: now {_b.get('current')} browsers"
                  + (f" (chosen: {_b['chosen']})" if _b.get("chosen") else " (testing 4, 8, 16: an hour each)") +
                  "".join(f"; {n}: {v['sent_per_hour']}/h sent, {v['captcha']} CAPTCHAs" for n, v in _b.get("results", {}).items()))
    except Exception as e:
        print(f"  platform numbers unavailable: {e}")
    print("\n== Last 15 agent events ==")
    for r in c.execute("SELECT ts, level, kind, message FROM events ORDER BY id DESC LIMIT 15"):
        print(f"  {ago(r['ts'])} [{r['level']}/{r['kind']}] {(r['message'] or '')[:150]}")
    print("\n== Last 24 hours ==")
    since = (now - dt.timedelta(hours=24)).isoformat()
    tot = {"tries": 0, "sent": 0, "bot": 0}
    site = ("COALESCE(a.ats,j.ats,'other')" if any(x[1] == "ats" for x in c.execute("PRAGMA table_info(attempts)"))
            else "COALESCE(j.ats,'other')")  # a database the agent has not updated yet
    for r in c.execute("SELECT " + site + " ats, count(*) n, sum(a.status='SUBMITTED_CONFIRMED') sent, "
                       "sum(a.status='BLOCKED' AND (a.reason LIKE '%CAPTCHA%' OR a.reason LIKE '%bot check%')) bot, "
                       "sum(a.status='NEEDS_REVIEW') rev FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE "
                       "a.started_at>=? AND a.finished_at IS NOT NULL GROUP BY 1 ORDER BY n DESC", (since,)):
        tot["tries"] += r["n"]; tot["sent"] += r["sent"] or 0; tot["bot"] += r["bot"] or 0
        print(f"  {r['ats']}: {r['n']} tries, {r['sent'] or 0} sent, {r['bot'] or 0} bot checks "
              f"({round(100 * (r['bot'] or 0) / r['n'])}%), {r['rev'] or 0} need you")
    print(f"  total: {tot['tries']} tries, {tot['sent']} sent ({tot['sent'] / 24:.1f}/hour), {tot['bot']} bot checks")
    try:
        from .usage import today as _today
        calls = _today()["day"].get("calls", 0)
        sent_today = c.execute("SELECT count(*) FROM jobs WHERE status='SUBMITTED_CONFIRMED' AND applied_at>=?",
                               (now.replace(hour=0, minute=0, second=0).isoformat(),)).fetchone()[0]
        print(f"  AI calls today: {calls}" + (f" ({calls / sent_today:.1f} per sent application)" if sent_today else ""))
    except Exception:
        pass
    try:
        st = _json.loads((c.execute("SELECT value FROM state WHERE key='attention_day'").fetchone() or ["{}"])[0])
        _lim = ConfigStore().settings().attention_daily_max
        print(f"\n== Handed to you ==\n  {st.get('n', 0)} on {st.get('day', '-')} (limit "
              f"{_lim or 'none'}); waiting for a later day: "
              + str(c.execute("SELECT count(*) FROM jobs WHERE status='PARKED'").fetchone()[0]))
        for r in c.execute("SELECT parked_status, substr(blocker,1,60) b, count(*) n FROM jobs WHERE status='PARKED' "
                           "GROUP BY 1,2 ORDER BY n DESC LIMIT 12"):
            print(f"    {r['n']:4} {r['parked_status']}: {r['b']}")
    except Exception:
        pass
    print("\n== Sources (last run) ==")
    print(f"  SerpApi key loaded: {'yes' if os.environ.get('SERPAPI_API_KEY') else 'NO (add SERPAPI_API_KEY to .env)'}")
    try:
        from .usage import serp_cap, today as _t
        print(f"  SerpApi searches today: {_t()['day'].get('serp', 0)} of {serp_cap(ConfigStore().settings().api_budget)}")
        from .usage import api_used as _au
        print(f"  Jooble calls today: {_au('jooble')} of 98 (free tier 100); Adzuna calls today: {_au('adzuna')} of 75")
    except Exception:
        pass
    for r in c.execute("SELECT s.source, s.started_at, s.found, s.new, s.error FROM source_runs s JOIN "
                       "(SELECT source, max(id) id FROM source_runs GROUP BY source) m ON m.id=s.id ORDER BY s.source"):
        print(f"  {r['source']}: {ago(r['started_at'])}, {r['found']} found, {r['new']} new"
              + (f", error: {r['error'][:80]}" if r['error'] else ""))
    try:
        last = _json.loads((c.execute("SELECT value FROM state WHERE key='last_cycle'").fetchone() or ["{}"])[0])
        for sid, v in ((last.get("summary") or {}).get("discover") or {}).items():
            if isinstance(v, dict) and v.get("skipped"):
                print(f"  {sid}: skipped ({v['skipped']})")
    except Exception:
        pass
    print("\n== Funnel by source (all time) ==")
    for r in c.execute("SELECT source, count(*) n, sum(status='REJECTED') rej, sum(status='QUALIFIED') q, "
                       "sum(status='SUBMITTED_CONFIRMED') sent, sum(status IN ('BLOCKED','NEEDS_REVIEW')) stuck "
                       "FROM jobs WHERE duplicate_of IS NULL GROUP BY source ORDER BY n DESC"):
        print(f"  {r['source']}: {r['n']} found, {r['rej'] or 0} rejected, {r['q'] or 0} queued, "
              f"{r['stuck'] or 0} blocked/need you, {r['sent'] or 0} sent")
    print("\n== Why postings were rejected (top 12) ==")
    rc = Counter()
    for r in c.execute("SELECT blocker FROM jobs WHERE status='REJECTED' AND duplicate_of IS NULL"):
        for part in (r[0] or "other").split("; "):
            rc[re.sub(r"\d+", "N", part.split(":")[0])[:70]] += 1
    for k, n in rc.most_common(12):
        print(f"  {n} x {k}")
    for f in ("update.drain", "logs/update.lock"):
        if (data_dir() / f).exists():
            print(f"\nnote: {f} exists (an update is in progress or was interrupted)")


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    _ensure_streams()
    ap = argparse.ArgumentParser(prog="job_agent", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve"); s.add_argument("--host", default="127.0.0.1"); s.add_argument("--port", type=int, default=8000)
    s.add_argument("--no-scheduler", action="store_true")
    sub.add_parser("setup")
    r = sub.add_parser("resume"); r.add_argument("action", choices=["add"]); r.add_argument("file"); r.add_argument("--label", default="default")
    d = sub.add_parser("discover"); d.add_argument("--source", action="append")
    sub.add_parser("qualify")
    run = sub.add_parser("run"); g = run.add_mutually_exclusive_group(); g.add_argument("--dry-run", action="store_true")
    g.add_argument("--live", action="store_true"); run.add_argument("--limit", type=int, default=5)
    sub.add_parser("sync"); sub.add_parser("review"); sub.add_parser("status"); sub.add_parser("ai-test"); sub.add_parser("gmail-test")
    gl = sub.add_parser("google-login"); gl.add_argument("--no-gmail", action="store_true")
    sub.add_parser("accounts"); sub.add_parser("idle"); sub.add_parser("health"); sub.add_parser("finish-list")
    sub.add_parser("questions")
    lb = sub.add_parser("llm-bench", help="measure the local GPU model on real tasks and compare with the cloud")
    lb.add_argument("--jobs", type=int, default=10); lb.add_argument("--cloud", type=int, default=4)
    lb.add_argument("--sweep", default="1,2,4"); lb.add_argument("--num-ctx", type=int, default=None)
    lb.add_argument("--think", choices=["low", "medium", "high"], default=None)
    sub.add_parser("llm-status")
    an = sub.add_parser("answer"); an.add_argument("label"); an.add_argument("value")
    ps = sub.add_parser("profile-set"); ps.add_argument("field"); ps.add_argument("value")
    sub.add_parser("profile-gaps")
    mp = sub.add_parser("metrics"); mp.add_argument("--hours", type=float, default=24)
    sub.add_parser("gmail-filters"); sub.add_parser("diagnose"); sub.add_parser("audit-blocked")
    rp = sub.add_parser("report"); rp.add_argument("--days", type=int, default=2)
    for c in ("start", "pause", "stop"):
        sub.add_parser(c)
    lv = sub.add_parser("live"); lv.add_argument("onoff", choices=["on", "off"])
    so = sub.add_parser("sources"); so.add_argument("--markdown", action="store_true")
    oc = sub.add_parser("oncall", help="on-call agent: status | check | doctor | fix INCIDENT | revert --reason R")
    oc.add_argument("action", choices=["status", "check", "report", "versions", "doctor", "fix", "revert", "rollback"])
    oc.add_argument("incident", nargs="?")
    oc.add_argument("--reason", default="reverted by hand")
    a = ap.parse_args(argv)

    _setup_logging()
    store = ConfigStore()
    if a.cmd == "setup":
        cmd_setup(store); return 0
    if a.cmd == "sources":
        cmd_sources(a.markdown); return 0
    if a.cmd == "diagnose":
        cmd_diagnose(); return 0
    if a.cmd == "oncall":
        return cmd_oncall(a)
    if a.cmd == "resume":
        from .profile.resume import add_resume
        rv = add_resume(store, Path(a.file), a.label)
        print("added resume", rv.id, rv.filename); return 0

    from .pipeline import Pipeline
    p = Pipeline(store)
    if a.cmd == "serve":
        from .web.app import run_server
        run_server(p, a.host, a.port, scheduler=not a.no_scheduler); return 0
    if a.cmd == "discover":
        print(json.dumps(p.discover(a.source), indent=1)); return 0
    if a.cmd == "qualify":
        print(json.dumps(p.qualify(), indent=1)); return 0
    if a.cmd == "run":
        live = True if a.live else False
        if live and not p.settings.live_mode:
            print("Live mode is off. Enable it first with: python -m job_agent live on"); return 2
        p.db.recover_interrupted()
        print(json.dumps(p.run_applications(a.limit, live=live), indent=1)); return 0
    if a.cmd == "sync":
        print(json.dumps(p.sync(), indent=1)); return 0
    if a.cmd == "review":
        for r in p.db.q("SELECT j.id, j.company, j.title, a.questions FROM jobs j JOIN attempts a ON a.id ="
                        " (SELECT max(id) FROM attempts WHERE job_id=j.id) WHERE j.status='NEEDS_REVIEW'"):
            print(f"APP-{r['id']:06d} {r['company']} | {r['title']}")
            for q in json.loads(r["questions"] or "[]"):
                print("   -", q.get("label"), "->", q.get("reason"))
        return 0
    if a.cmd == "status":
        for r in p.db.q("SELECT status, count(*) n FROM jobs GROUP BY status ORDER BY n DESC"):
            print(f"{r['status']:22} {r['n']}")
        print("state:", p.state(), "| live:", p.settings.live_mode, "| submitted today:", p.submitted_today())
        from .profile.llm import limit_state
        from .usage import today
        from .profile.llm import LLM
        lim = LLM().waiting() or {}
        print("AI backend:", p.settings.llm.backend, "| calls today:", today()["day"].get("calls", 0),
              "| API $ today:", today()["day"].get("usd", 0.0),
              f"| waiting for limit reset until {lim['until']}" if lim else "")
        return 0
    if a.cmd == "google-login":
        from .tracking.google_setup import login
        info = login(p.settings.sheets_spreadsheet_name, gmail=not a.no_gmail)
        print("Google connected. Building the tracker tabs...")
        if "gmail" in info:
            print("Gmail (read-only, for verification codes and job alerts):", info["gmail"])
        print(p.sync())
        print("Your tracker:", info["sheet_url"])
        print("Restart the agent so it picks this up:  Stop-ScheduledTask JobAgent; Start-ScheduledTask JobAgent")
        return 0
    if a.cmd == "questions":  # every distinct question that sent an application to Needs you, most frequent first
        from collections import Counter as _C
        from .profile.answers import norm_q as _nq
        qs, label, opts = _C(), {}, {}
        for r in p.db.q("SELECT a.questions FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE "
                        "a.id=(SELECT max(id) FROM attempts WHERE job_id=j.id) AND j.status IN ('NEEDS_REVIEW','PARKED','FAILED')"):
            for x in json.loads(r[0] or "[]"):
                k = _nq(x.get("label") or "")
                if not k or k in (p.store.profile().saved_answers or {}):
                    continue
                qs[k] += 1
                label.setdefault(k, (x.get("label") or "")[:160])
                if x.get("options"):
                    opts.setdefault(k, x["options"][:8])
        for i, (k, n) in enumerate(qs.most_common(40), 1):
            print(f"{i}. ({n}x) {label[k]}" + (f"   options: {' / '.join(map(str, opts[k]))}" if k in opts else ""))
        if not qs:
            print("no open questions")
        return 0
    if a.cmd == "profile-gaps":  # confirmed facts still missing (each one sends some questions to Needs you)
        prof = p.store.profile()
        for k, f in type(prof).model_fields.items():
            v = getattr(prof, k)
            if v in (None, "", []) and k not in ("preferred_name", "resume_text", "resumes", "security_clearance"):
                print("missing:", k)
        for k in ("criminal_record", "previously_terminated", "non_compete", "related_to_employee", "government_official",
                  "background_check_consent", "drug_test_consent", "sms_consent", "agree_to_arbitration",
                  "export_control_eligible", "clearance_eligible", "military_service", "employment_restrictions",
                  "conflict_of_interest", "share_with_partners", "finra_registered"):
            if not (prof.disclosures.get(k) or {}).get("confirmed"):
                print("missing: disclosure:" + k)
        return 0
    if a.cmd == "profile-set":  # set one confirmed profile fact locally (never in the repo), then retry held jobs
        from .config import Profile as _P
        prof = p.store.profile()
        raw = a.value.strip()
        yes = raw.lower() in ("yes", "y", "true", "1")
        if a.field.startswith("eeo:"):  # e.g. eeo:hispanic No ; eeo:race_fallback "White;East Asian"
            k = a.field.split(":", 1)[1]
            prof.eeo_answers[k] = [x.strip() for x in raw.split(";") if x.strip()] if k in ("race_fallback", "race_multi") \
                else raw
            prof.eeo_policy = "answers"
        elif a.field.startswith("disclosure:"):  # e.g. disclosure:criminal_record no
            prof.disclosures[a.field.split(":", 1)[1]] = {"answer": yes if raw.lower() in ("yes", "y", "no", "n", "true",
                                                                                          "false") else raw,
                                                          "confirmed": True}
        else:
            fld = _P.model_fields.get(a.field)
            ann = str(fld.annotation) if fld else ""
            if fld is None or a.field in ("education", "experience", "skills", "resumes", "saved_answers", "resume_text",
                                          "disclosures", "eeo_answers"):
                print("unknown or structured field; settable fields: " + ", ".join(
                    k for k, f in _P.model_fields.items() if re.search(r"str|bool|float|int", str(f.annotation))
                    and "list" not in str(f.annotation) and "dict" not in str(f.annotation)))
                return 2
            if "list" in ann:
                v = [x.strip() for x in raw.split(";") if x.strip()]
            elif "bool" in ann:
                v = yes
            elif "float" in ann or "int" in ann:
                v = float(raw)
            else:
                v = raw
            setattr(prof, a.field, v)
        p.store.save_profile(prof)
        print(f"set {a.field}; {p.requeue_reviews()} application(s) back in the queue")
        return 0
    if a.cmd == "answer":  # save one answer locally (never in the repo) and retry the jobs waiting on questions
        from .profile.answers import norm_q as _nq
        prof = p.store.profile()
        k = _nq(a.label)
        if k in ("street address", "legal address", "home address", "address"):
            prof.street_address = a.value
        elif k in ("salary", "salary expectation", "desired salary"):
            prof.salary_expectation = a.value
        prof.saved_answers[k] = a.value
        p.store.save_profile(prof)
        print(f"saved '{k}'; {p.requeue_reviews()} application(s) back in the queue")
        return 0
    if a.cmd == "metrics":
        from .metrics import format_table, platform_metrics
        print(format_table(platform_metrics(p.db, a.hours, p.settings.rate_limits.parallel_workers)))
        b = p.db.get_state("worker_bench", {}) or {}
        if b:
            print(f"  browser-count test: now {b.get('current')} browsers"
                  + (f" (chosen: {b['chosen']})" if b.get("chosen") else "") +
                  "".join(f"; {n}: {v['sent_per_hour']}/h, {v['captcha']} CAPTCHAs" for n, v in b.get("results", {}).items()))
        return 0
    if a.cmd == "finish-list":  # bot-check jobs to finish by hand, as a page of links
        path = finish_list(p)
        print(f"Open this page in your browser: {path}")
        try:
            os.startfile(str(path))  # Windows: open it right away
        except Exception:
            pass
        return 0
    if a.cmd == "health":  # used by the keep-alive task: exit 3 when the agent should be applying but is wedged
        code, why = health(p)
        print(why)
        return code
    if a.cmd == "idle":  # exit 0 when no application is being filled in (used by the auto-updater)
        from .db import iso as _iso
        from .models import utcnow as _now
        from datetime import timedelta as _td
        busy = p.db.one("SELECT count(*) FROM attempts WHERE finished_at IS NULL AND started_at>=?",
                        (_iso(_now() - _td(minutes=20)),))[0]
        print("busy" if busy else "idle")
        return 1 if busy else 0
    if a.cmd == "audit-blocked":
        first = p.db.get_state("blocked_audit_1211")
        a2 = p.audit_blocked(requeue=False)
        if isinstance(first, dict):
            print(f"At the update: {first['total']} blocked; re-queued {first['requeued']} "
                  f"({first['recoverable']}); by platform {first['by_ats']}\n")
        print(f"Blocked now: {a2['total']}")
        for k in ("by_ats", "recoverable", "by_reason", "by_company"):
            print(f"\n{k.replace('_', ' ')}:")
            for name, n in sorted(a2[k].items(), key=lambda x: -x[1])[:20]:
                print(f"  {n:3d}  {name}")
        return 0
    if a.cmd == "report":
        import json as _j
        from pathlib import Path as _P
        from .db import iso as _iso
        from .models import utcnow as _now
        from datetime import timedelta as _td
        print(f"Live applications in the last {a.days} day(s):\n")
        rows = p.db.q("SELECT j.*, (SELECT max(started_at) FROM attempts t WHERE t.job_id=j.id AND t.mode='live') AS live_at "
                      "FROM jobs j WHERE j.id IN (SELECT job_id FROM attempts WHERE mode='live' AND started_at>=?) "
                      "ORDER BY live_at", (_iso(_now() - _td(days=a.days)),))
        for r in rows:
            sd = _j.loads(r["score_detail"] or "{}")
            sd = {**sd, **(sd.get("components") or {})}
            pv = _j.loads(r["provenance"] or "{}")
            tj = _P(r["resume_path"]).with_suffix(".json") if r["resume_path"] else None
            tinfo = _j.loads(tj.read_text(encoding="utf-8")) if tj and tj.exists() else {}
            print(f"- {r['company']} | {r['title']} | {r['location']}")
            print(f"    status: {r['status']}  {('(' + (r['blocker'] or '')[:150] + ')') if r['blocker'] else ''}")
            print(f"    level: {r['seniority']}, required years in posting: {sd.get('min_years')}, "
                  f"salary: {r['salary'] or 'not listed'}, score {r['score']}, skills matched: {', '.join(sd.get('skills_matched') or [])}")
            ch = tinfo.get("changes") or []
            made = [c for c in ch if not c.startswith("kept original")]
            print(f"    resume: {r['resume_version'] or '-'}; tailoring: {tinfo.get('method', 'none')}, "
                  f"{len(made)} edit(s){': ' + '; '.join(made[:6]) if made else ''}"
                  f"{f' ({len(ch) - len(made)} rewrite(s) rejected by the fact check)' if len(ch) > len(made) else ''}")
            n_att = p.db.one("SELECT count(*) FROM attempts WHERE job_id=? AND mode='live' AND submit_clicked=1", (r["id"],))[0]
            print(f"    submit clicked {n_att} time(s)")
            if pv.get("fit"):
                print(f"    fit check: {pv['fit']}")
            print(f"    confirmation: {(r['confirmation'] or '-')[:150]}")
        queued = p.db.one("SELECT count(*) FROM jobs WHERE status='QUALIFIED'")[0]
        print(f"\n{len(rows)} application(s). Queue: {queued}")
        return 0
    if a.cmd == "gmail-test":
        from .tracking.google_setup import check_gmail
        res = check_gmail()
        print("Gmail:", res)
        return 0 if res == "ok" else 1
    if a.cmd == "accounts":
        from .accounts import Accounts, store_kind
        print("Passwords are kept in:", store_kind())
        for acc in Accounts(p.db).list():
            print(f"{acc['host']:40} {acc['username']:30} {acc.get('companies') or ''}")
        print("Show a password in the dashboard (Accounts tab).")
        return 0
    if a.cmd == "gmail-filters":
        from .tracking.gmail_filters import setup
        print("A Google sign-in page opens: allow it once (this access is used now and not saved).")
        for r in setup():
            print(f"{r['label']}: filter {r['filter']}, {r['moved_from_inbox']} existing emails moved out of the inbox")
        return 0
    if a.cmd == "llm-bench":
        from .inference.bench import run as bench
        rep = bench(a.jobs, a.cloud, a.sweep, a.num_ctx, a.think)
        return 1 if rep.get("error") else 0
    if a.cmd == "llm-status":
        from .inference import store as istore
        from .inference import sysstats
        from .inference.router import get_router
        r = get_router(p.settings.llm.local)
        from .inference import learning
        print(json.dumps({"local": r.status() if r else {"enabled": False}, "usage_24h": istore.summary(24),
                          "learning": learning.status(p.settings.llm.local) if r else None,
                          "system": sysstats.snapshot()}, indent=1, default=str))
        return 0
    if a.cmd == "ai-test":
        from .profile.llm import LLM, clear_limit
        clear_limit()
        llm = LLM()
        if not llm.configured:
            print(f"AI backend '{p.settings.llm.backend}' is not usable (set llm.backend in settings; "
                  "claude_code needs the `claude` CLI signed in, api needs ANTHROPIC_API_KEY)"); return 1
        print("Claude:", llm.call("Reply with the single word OK.", max_tokens=20) or "no answer (see log / limit state)")
        if llm.fallback is not None:
            fb = llm.fallback
            try:
                print("ChatGPT fallback (Codex CLI):", fb.call("Reply with the single word OK.", 20, "low", None)
                      or "no answer (run `codex login` and sign in with ChatGPT)")
            except Exception as e:
                print("ChatGPT fallback (Codex CLI):", str(e)[:200])
        elif p.settings.llm.fallback == "codex":
            print("ChatGPT fallback: Codex CLI not found (install: npm install -g @openai/codex, then `codex login`)")
        return 0
    if a.cmd in ("start", "pause", "stop"):
        p.set_state({"start": "running", "pause": "paused", "stop": "stopped"}[a.cmd]); print("ok"); return 0
    if a.cmd == "live":
        (p.enable_live() if a.onoff == "on" else p.disable_live()); print("live mode", a.onoff); return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
