"""The on-call loop inside the agent: detect, fix on the spot, escalate what persists, watch shipped fixes."""
from __future__ import annotations

import json
import logging
import re
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from typing import Callable, Optional

from ..config import REPO_ROOT, data_dir
from ..db import iso, parse_iso
from ..models import utcnow
from . import checkpoints, detect, errors, fixer, report

log = logging.getLogger("job_agent.oncall")


def spawn_process(args: list[str]) -> None:
    """Start ``python -m job_agent oncall ...`` on its own: no window, and it outlives an agent restart."""
    logf = open(data_dir() / "logs" / "oncall.log", "a", encoding="utf-8")
    cmd = [sys.executable, "-m", "job_agent", "oncall", *args]
    kw: dict = dict(cwd=str(REPO_ROOT), stdin=subprocess.DEVNULL, stdout=logf, stderr=logf, close_fds=True)
    if os.name == "nt":
        base = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:  # leave the scheduled task's job object, so stopping the agent's task does not end the fix
            subprocess.Popen(cmd, creationflags=base | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0), **kw)
            return
        except OSError:
            subprocess.Popen(cmd, creationflags=base, **kw)
            return
    subprocess.Popen(cmd, start_new_session=True, **kw)


REPEAT_HOURS = 24
# Report issues come back every 2 hours under new names while the situation lasts (sites showing CAPTCHAs, Workday
# behind Cloudflare, no new postings on a holiday). Each one was a full Claude Code investigation ending in "no code
# change": 8 in a row on 2026-12-24/25. One investigation per theme a day is enough; questions the agent can't
# answer are left out, because new questions often do have a fix.
THEMES = [("workday", r"workday|cloudflare"), ("captcha", r"captcha|bot ?check"),
          ("needs_you", r"needs ?(you|review)|question|answer"),
          ("discovery", r"new (postings|jobs)|discovery|supply|quota|dry|scans? (find|run)"),
          ("stale_or_paused", r"stale|paused")]
NO_REPEAT_LIMIT = {"needs_you"}


def theme(key: str, summary: str = "") -> Optional[str]:
    for text in (key.split(":", 1)[-1].replace("-", " ").replace("_", " ").lower(), summary.lower()):
        for name, rx in THEMES:
            if re.search(rx, text):
                return name
    return None


def investigated_recently(key: str, summary: str, now: datetime, h: Optional[list] = None) -> Optional[str]:
    """The key of a report issue with the same theme that Claude Code investigated in the last REPEAT_HOURS and
    found no cause in the code for, or None."""
    t = theme(key, summary)
    if not t or t in NO_REPEAT_LIMIT:
        return None
    for e in reversed(h if h is not None else fixer.history()):
        if e.get("action") != "fix" or e.get("kind") != "report_issue" or e.get("outcome") != "diagnosed_only":
            continue
        try:
            if now - parse_iso(e["at"]) > timedelta(hours=REPEAT_HOURS):
                break
        except Exception:
            continue
        if theme(e.get("key", ""), e.get("summary", "")) == t:
            return e.get("key")
    return None


class OnCall:
    HEAL_EVERY = {"cycle_failures": 10, "apply_loop_failures": 10, "scan_stale": 10, "idle_browsers": 10,
                  "resting_pileup": 20}  # minutes between on-the-spot fixes of the same kind

    def __init__(self, scheduler, spawn: Callable[[list[str]], None] = spawn_process):
        self.sched = scheduler
        self.p = scheduler.p
        self.spawn = spawn
        self.up_since = utcnow()
        self.seen: dict[str, dict] = {}
        self._healed: dict[str, float] = {}
        self._told: set[str] = set()
        self._reporting = False
        self._spawned_at = -1e9  # monotonic time of the last fix started from here
        self.sync_reports = False  # tests: run the report inline
        self.report_hooks: dict = {}  # tests: fake triage / diagnose text / delivery

    # ------------------------------------------------------------ main check
    def check(self, now: Optional[datetime] = None) -> dict:
        p, db = self.p, self.p.db
        oc = p.settings.oncall
        now = now or utcnow()
        findings = detect.run(p, oc.idle_minutes, self.up_since, now)
        rep: dict = {"at": iso(now), "findings": [f.as_dict() for f in findings], "did": [], "escalated": []}
        keys = {f.key for f in findings}
        for k in [k for k in self.seen if k not in keys]:
            db.log("oncall", "cleared: " + self.seen.pop(k)["summary"][:300], "info")
        for f in findings:
            s = self.seen.setdefault(f.key, {"first": iso(now), "checks": 0, "summary": f.summary})
            s["checks"] += 1
            s["summary"] = f.summary
            if s["checks"] == 1:
                db.log("oncall", "found: " + f.summary[:400], "warning")
            elif f.kind == "send_gap" and now - parse_iso(s.get("logged_at") or s["first"]) >= timedelta(hours=1):
                db.log("oncall", "hourly no-send check: " + f.summary[:600], "warning")  # the why, every hour
                s["logged_at"] = iso(now)
            try:
                rep["did"] += self.heal(f)
            except Exception as e:
                log.exception("on-the-spot fix failed")
                rep["did"].append(f"on-the-spot fix for {f.kind} failed: {e}")
        try:
            rep["probation"] = self.probation(findings, now)
        except Exception as e:
            log.exception("probation check failed")
            rep["probation"] = f"check failed: {e}"
        for f in findings:
            if f.escalate and self.seen[f.key]["checks"] >= f.persist_checks:
                rep["escalated"].append({"key": f.key, "result": self.escalate(f, now)})
        if rep["did"]:
            db.log("oncall", "did: " + "; ".join(rep["did"])[:1500], "warning")
        db.set_state("oncall", rep)
        try:
            rep["checkpoint"] = self.versions(now)
        except Exception as e:
            log.exception("version checkpoint failed")
            rep["checkpoint"] = f"failed: {e}"
            db.set_state("oncall", rep)
        if oc.report_every_minutes > 0 and report.due(p, oc, now) and not self._reporting:
            self._reporting = True
            if self.sync_reports:
                self.report(findings)
            else:
                threading.Thread(target=self.report, args=(findings,), name="job-agent-oncall-report",
                                 daemon=True).start()
        return rep

    def report(self, findings: list) -> Optional[dict]:
        """The periodic report (it can take a minute when Claude reads it, so it runs on its own thread)."""
        try:
            rep = report.make_report(self.p, findings, self.p.settings.oncall, **self.report_hooks)
            # every issue the report names is acted on, not just noted (D, 2026-12-17: 'implement fixes whenever
            # the on-call agent reports back... permanently'): Claude Code investigates each one and ships a fix
            # when the cause is in the code, inside the same daily budget, probation and safety rails as any fix
            for issue in rep.get("issues", []):
                f = detect.Finding("report_issue", "report:" + issue["key"][:80], issue["issue"][:300],
                                   escalate=True, persist_checks=1,
                                   detail={"evidence": issue.get("evidence", ""), "report_file": rep.get("file"),
                                           "report_headline": rep["headline"]})
                s = self.seen.setdefault(f.key, {"first": rep["at"], "checks": 0, "summary": f.summary})
                s["checks"] += 1
                self.escalate(f, utcnow())
            return rep
        except Exception as e:
            log.exception("on-call report failed")
            self.p.db.log("oncall", f"on-call report failed: {e}", "error")
            return None
        finally:
            self._reporting = False

    # ------------------------------------------------------------ on-the-spot fixes
    def _due(self, kind: str) -> bool:
        last = self._healed.get(kind, 0)
        if time.time() - last < self.HEAL_EVERY.get(kind, 10) * 60:
            return False
        self._healed[kind] = time.time()
        return True

    def heal(self, f: detect.Finding) -> list[str]:
        p, db, sched = self.p, self.p.db, self.sched
        did: list[str] = []
        if f.kind == "error_burst" or not self._due(f.kind):
            return did
        if f.kind in ("cycle_failures", "scan_stale"):
            if not sched.loop_alive():
                sched.restart_loop()
                did.append("the scan loop had stopped: restarted it")
            sched.poke()
            did.append("started a scan now")
        elif f.kind in ("idle_browsers", "apply_loop_failures"):
            from ..pipeline import update_pending
            drain = data_dir() / "update.drain"
            if update_pending() and drain.exists() and time.time() - drain.stat().st_mtime > 20 * 60:
                drain.unlink(missing_ok=True)
                did.append("removed a leftover update pause")
            n = db.recover_interrupted(older_than_minutes=30)
            if n:
                did.append(f"freed {n} applications stuck for 30+ minutes")
            n = db.xn("DELETE FROM claims WHERE at < ?", (iso(utcnow() - timedelta(minutes=30)),))
            if n:
                did.append(f"cleared {n} stale claims")
            sched.restart_apply()
            did.append("restarted the browsers")
        elif f.kind == "resting_pileup":
            sched.poke()
            did.append("started a scan to find jobs on sites that are not resting")
        elif f.kind == "send_gap":
            try:
                n = p.requeue_answerable()
                if n:
                    did.append(f"{n} Needs-you job(s) now answerable: back in the queue")
            except Exception:
                pass
            if not sched.loop_alive():
                sched.restart_loop()
                did.append("the scan loop had stopped: restarted it")
            sched.poke()
            did.append("started a scan now")
        return did

    # ------------------------------------------------------------ escalation
    def _tell_once(self, key: str, message: str) -> str:
        if key not in self._told:
            self._told.add(key)
            fixer.notify(message, "warning", self.p.db)
        return message

    def escalate(self, f: detect.Finding, now: datetime) -> str:
        oc = self.p.settings.oncall
        s = self.seen[f.key]
        again = timedelta(hours=1 if f.kind == "send_gap" else 2)  # the no-sends check runs every hour
        if s.get("escalated_at") and now - parse_iso(s["escalated_at"]) < again:
            return "already being handled"
        if f.kind == "report_issue":
            seen_before = investigated_recently(f.key, f.summary, now)
            if seen_before:
                s["escalated_at"] = iso(now)
                log.info("on-call: %s is the same situation as %s, investigated in the last %dh with no code "
                         "cause; not investigated again", f.key, seen_before, REPEAT_HOURS)
                return f"already investigated as {seen_before}"
        if not oc.auto_fix:
            return self._tell_once(f.key, f"{f.summary[:200]}. Automatic fixes are off (oncall.auto_fix), so this "
                                          "needs you.")
        if fixer.Lock().held() or time.monotonic() - self._spawned_at < 300:
            # the fix just started may not hold its lock yet: several report issues found in one pass used to
            # start one fix each, in the same second, under one incident id (2026-12-21)
            return "another fix is running"
        act = fixer.active()
        if act.get("status") in ("shipped", "deployed", "reverting"):
            return "waiting: a shipped fix is on probation"
        h = fixer.history()
        if fixer.needs_human(f.key, h):
            return self._tell_once(f.key, f"{f.summary[:200]}. An earlier automatic fix for this did not hold, so "
                                          "this needs you.")
        if fixer.tries_for(f.key, h) >= oc.max_tries_per_problem:
            return self._tell_once(f.key, f"{f.summary[:200]}. {oc.max_tries_per_problem} automatic fixes were "
                                          "tried already, so this needs you.")
        if fixer.fixes_today(h) >= oc.max_fixes_per_day:
            return self._tell_once("budget", f"{oc.max_fixes_per_day} automatic fixes in the last 24 hours (the "
                                             "limit): new problems wait for you or tomorrow.")
        inc = self.incident(f, now)
        path = fixer.oncall_dir() / "incidents" / f"{inc['id']}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(inc, indent=1, default=str), encoding="utf-8")
        s["escalated_at"] = iso(now)
        self._spawned_at = time.monotonic()
        self.spawn(["fix", str(path)])
        fixer.notify(f"{f.summary[:200]} -> survived the automatic recovery; Claude Code is investigating "
                     "and will fix it if the cause is in the code", "warning", self.p.db)
        return "investigating"

    def incident(self, f: detect.Finding, now: datetime) -> dict:
        p, db = self.p, self.p.db
        s = p.settings
        tbs = [f.detail["traceback"]] if f.detail.get("traceback") else []
        for text in [f.detail.get("error") or ""] + list(f.detail.get("examples") or []):
            if text:
                tbs += [t for t in errors.matching(text) if t not in tbs]
        events = [dict(r) for r in db.q("SELECT ts, level, kind, message FROM events WHERE level IN "
                                        "('warning','error') ORDER BY id DESC LIMIT 60")]
        slug = re.sub(r"[^a-z0-9]+", "-", f.key.split(":", 1)[-1].lower()).strip("-")[:40]
        iid = now.strftime("%Y%m%d-%H%M%S") + "-" + f.kind.replace("_", "-") + (f"-{slug}" if slug else "")
        return {"id": iid, "key": f.key, "kind": f.kind,
                "summary": f.summary, "detail": f.detail, "first_seen": self.seen[f.key]["first"],
                "checks": self.seen[f.key]["checks"], "tracebacks": tbs[:4],
                "thread_stacks": errors.thread_stacks() if f.kind in ("scan_stale", "idle_browsers") else "",
                "diagnose": (open(f.detail["report_file"], encoding="utf-8").read()[-12000:]
                             if f.detail.get("report_file") and os.path.exists(f.detail["report_file"]) else ""),
                "recent_events": events, "agent_state": p.state(),
                "settings": {"live_mode": s.live_mode, "scan_interval_minutes": s.scan_interval_minutes,
                             "parallel_workers": s.rate_limits.parallel_workers, "llm_backend": s.llm.backend},
                "recovery_already_tried": "restart browsers / rescan / release held jobs, every few minutes"}

    # ------------------------------------------------------------ version checkpoints
    def versions(self, now: datetime) -> Optional[str]:
        """Every few hours: store each version's numbers; roll back if the running one is clearly worse."""
        p, db = self.p, self.p.db
        oc = p.settings.oncall
        if oc.checkpoint_every_minutes <= 0 or not checkpoints.due(db, oc.checkpoint_every_minutes, now):
            return None
        head = self.head()
        checkpoints.checkpoint(db, head, now)
        h = fixer.history()
        bad = tuple(e.get("bad") for e in h if e.get("action") == "rollback" and e.get("bad"))
        reg = checkpoints.regression(db, head, oc, now, bad=bad)
        if not reg:
            return "checkpoint saved"
        key = f"rollback:{reg['bad']}"
        if not oc.rollback_enabled:
            return self._tell_once(key, f"version {reg['bad'][:8]} applies worse than {reg['good'][:8]} "
                                        f"({'; '.join(reg['reasons'])}). Automatic rollback is off, so this needs you.")
        if any(e.get("key") == key for e in h):
            return "rollback already tried for this version"
        cut = now - timedelta(hours=24)
        if sum(1 for e in h if e.get("action") == "rollback" and (parse_iso(e.get("at")) or cut) > cut) >= oc.max_rollbacks_per_day:
            return self._tell_once(key, f"version {reg['bad'][:8]} applies worse than {reg['good'][:8]} "
                                        f"({'; '.join(reg['reasons'])}), but a rollback already ran today: this needs you.")
        if fixer.Lock().held() or fixer.active().get("status") in ("shipped", "deployed", "reverting"):
            return "regression found; waiting for the current fix to finish"
        reg["id"] = now.strftime("%Y%m%d-%H%M%S") + "-rollback"
        path = fixer.oncall_dir() / "incidents" / f"{reg['id']}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(reg, indent=1, default=str), encoding="utf-8")
        self.spawn(["rollback", str(path)])
        fixer.notify(f"version {reg['bad'][:8]} applies worse than {reg['good'][:8]} ({'; '.join(reg['reasons'])}): "
                     "rolling back to it and looking for the change that caused it", "error", db)
        return "rolling back: " + "; ".join(reg["reasons"])

    def head(self) -> str:
        return fixer.git_head()

    # ------------------------------------------------------------ probation
    def probation(self, findings: list[detect.Finding], now: datetime) -> Optional[str]:
        act = fixer.active()
        if act.get("status") not in ("shipped", "deployed"):
            return None
        bad = ""
        try:
            bad = (data_dir() / "update.bad").read_text(encoding="utf-8").strip()
        except OSError:
            pass
        if bad and (bad == act["fix_sha"] or fixer.contains(act["fix_sha"], bad)):
            return self._revert(act, "installing it failed (the agent did not start or tests failed on this PC), "
                                     "so the updater went back to the previous version")
        if not fixer.contains(act["fix_sha"], fixer.git_head()):
            if now - (parse_iso(act.get("shipped_at")) or now) > timedelta(hours=3):
                fixer.set_active({**act, "status": "not_installed"})
                fixer.notify("the on-call fix was merged but not installed on this PC within 3 hours "
                             "(see data\\logs\\update.log)", "warning", self.p.db)
                return "not installed"
            return "waiting for the update to install it"
        if act["status"] == "shipped":
            act = {**act, "status": "deployed", "deployed_at": iso(now)}
            fixer.set_active(act)
        age = now - (parse_iso(act.get("deployed_at")) or now)
        same = [f for f in findings if f.key == act.get("key") and self.seen[f.key]["checks"] >= 2]
        new = [f for f in findings if f.escalate and f.kind in ("cycle_failures", "apply_loop_failures", "error_burst")
               and f.key != act.get("key") and self.seen[f.key]["checks"] >= 2
               and (parse_iso(self.seen[f.key]["first"]) or now) >= (parse_iso(act.get("deployed_at")) or now)]
        if same and age > timedelta(minutes=15):
            return self._revert(act, "the same problem came back after the fix was installed: " + same[0].summary[:200])
        if new:
            return self._revert(act, "a new repeating error started after the fix was installed: " + new[0].summary[:200])
        if age > timedelta(minutes=self.p.settings.oncall.probation_minutes):
            fixer.set_active({**act, "status": "resolved", "resolved_at": iso(now)})
            fixer.record({"action": "probation", "id": act.get("id"), "key": act.get("key"), "outcome": "held"})
            fixer.notify(f"the on-call fix held for {self.p.settings.oncall.probation_minutes} minutes: "
                         f"{act.get('summary', '')[:200]}", "info", self.p.db)
            return "held"
        return f"on probation for {int(age.total_seconds() // 60)} minutes"

    def _revert(self, act: dict, reason: str) -> str:
        fixer.set_active({**act, "status": "reverting"})
        fixer.notify("taking back the on-call fix: " + reason, "error", self.p.db)
        self.spawn(["revert", "--reason", reason[:400]])
        return "reverting: " + reason
