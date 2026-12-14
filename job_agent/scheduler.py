"""Continuous operation: scan every N minutes, apply within limits, sync the tracker.

States (persisted): running | paused | stopped.
  paused  - discovery keeps running, no applications are sent
  stopped - nothing runs (kill switch: also the file data/KILL)
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import timedelta

from .db import iso, parse_iso
from .models import utcnow
from .pipeline import Pipeline

log = logging.getLogger("job_agent.scheduler")


class Scheduler:
    def __init__(self, pipeline: Pipeline):
        self.p = pipeline
        self._thread: threading.Thread | None = None
        self._wake = threading.Event()
        self._exit = False
        self.busy = False

    def start_thread(self) -> None:
        try:
            self.p._migrate_settings()  # right at start, so new settings and Profile questions show immediately
        except Exception:
            log.exception("settings migration failed")
        n = self.p.db.recover_interrupted()
        if n:
            log.warning("recovered %d interrupted attempts", n)
        from .oncall import errors
        from .oncall.agent import OnCall
        errors.install()  # keeps recent tracebacks for the on-call agent
        try:  # which code version runs from now on, for the version checkpoints
            from .oncall import checkpoints, fixer
            sha = fixer.git_head()
            checkpoints.record_start(self.p.db, sha, fixer.git("log", "-1", "--format=%s")[1].strip() if sha else "")
        except Exception:
            log.exception("could not record the running version")
        self.oncall = OnCall(self)
        self._thread = threading.Thread(target=self.loop, name="job-agent-scheduler", daemon=True)
        self._thread.start()
        self._applier = threading.Thread(target=self.apply_loop, name="job-agent-apply", daemon=True)
        self._applier.start()
        self._wd_last = time.time()
        self._oc_last = time.time()
        self._watchdog = threading.Thread(target=self.watchdog_loop, name="job-agent-watchdog", daemon=True)
        self._watchdog.start()

    # ------------------------------------------------------------ watchdog
    def watchdog_loop(self) -> None:
        """Every few minutes the on-call agent looks for blockages (failing scans, idle browsers, stale scans,
        work stuck behind resting sites, repeating errors) whether or not anything was sent. Every 30 minutes:
        if nothing was sent in the last 30 minutes, find out why and fix what can be fixed."""
        while not self._exit:
            time.sleep(60)
            oc = self.p.settings.oncall
            if oc.enabled and getattr(self, "oncall", None) is not None and \
                    time.time() - getattr(self, "_oc_last", 0) >= max(1, oc.check_minutes) * 60:
                self._oc_last = time.time()
                try:
                    self.oncall.check()
                except Exception as e:
                    log.exception("on-call check failed")
                    self.p.db.log("oncall", f"on-call check failed: {e}", "error")
            if time.time() - getattr(self, "_wd_last", 0) < 1800:
                continue
            self._wd_last = time.time()
            try:
                self.watchdog()
            except Exception as e:
                log.exception("watchdog failed")
                self.p.db.log("watchdog", f"watchdog check failed: {e}", "error")

    def watchdog(self) -> dict:
        import json as _json
        from .config import data_dir
        from .pipeline import update_pending
        from .profile.llm import LLM
        p, db = self.p, self.p.db
        since = iso(utcnow() - timedelta(minutes=30))
        sent = db.one("SELECT count(*) FROM jobs WHERE status IN ('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN') "
                      "AND applied_at>=?", (since,))[0]
        rep: dict = {"at": iso(utcnow()), "sent_last_30_min": sent, "found": [], "did": []}
        try:
            n = p.requeue_answerable()
            if n:
                rep["did"].append(f"{n} Needs-you job(s) now answerable: back in the queue")
        except Exception as e:
            db.log("watchdog", f"requeue check failed: {e}", "error")
        if sent or p.state() != "running" or p.killed():
            if p.state() != "running":
                rep["found"].append(f"agent is {p.state()} (left as you set it)")
            db.set_state("watchdog", rep)
            return rep
        found, did = rep["found"], rep["did"]
        w = LLM().waiting()
        if w:
            found.append(f"AI paused until {w['until']}: {str(w.get('reason', ''))[:120]}")
        drain = data_dir() / "update.drain"
        if update_pending() and time.time() - drain.stat().st_mtime > 20 * 60:
            drain.unlink(missing_ok=True)
            did.append("removed a leftover update pause")
        n = db.recover_interrupted(older_than_minutes=30)
        if n:
            did.append(f"freed {n} applications stuck for 30+ minutes")
        n = db.xn("DELETE FROM claims WHERE at < ?", (iso(utcnow() - timedelta(minutes=30)),))
        if n:
            did.append(f"cleared {n} stale claims")
        prog = db.get_state("apply_progress", {}) or {}
        stale = parse_iso(prog.get("at")) is None or utcnow() - parse_iso(prog.get("at")) > timedelta(minutes=15)
        if not self._applier.is_alive() or stale:
            found.append("the apply loop had stopped" if not self._applier.is_alive() else
                         "the apply loop hadn't picked a job for 15+ minutes")
            self._applier = threading.Thread(target=self.apply_loop, name="job-agent-apply", daemon=True)
            self._applier.start()
            did.append("restarted the browsers")
        ready = p.queue(limit=500)
        rep["ready_in_queue"] = len(ready)
        held = db.one("SELECT count(*) FROM jobs WHERE status='QUALIFIED' AND not_before > ?", (iso(utcnow()),))[0]
        if held:
            found.append(f"{held} jobs waiting for a retry time")
        if len(ready) < 20:
            n = p.requeue_bot_checks(hours=2)
            if n:
                did.append(f"retried {n} bot-check applications early")
            n = db.xn("UPDATE jobs SET not_before=NULL WHERE status='QUALIFIED' AND not_before > ?", (iso(utcnow()),))
            if n:
                did.append(f"released {n} jobs from their retry wait")
            found.append(f"only {len(ready)} jobs ready to send")
        self.poke()
        did.append("started a scan of every board now")
        oc = db.get_state("oncall") or {}  # what the on-call checks see (they run every few minutes)
        found += [f"on-call: {f.get('summary', '')[:160]}" for f in oc.get("findings", [])]
        db.set_state("watchdog", rep)
        db.log("watchdog", "no applications in 30 min. Found: " + ("; ".join(found) or "nothing wrong") +
               ". Did: " + "; ".join(did), "warning")
        log.warning("watchdog: %s", _json.dumps(rep))
        return rep

    def loop_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def restart_loop(self) -> None:
        self._thread = threading.Thread(target=self.loop, name="job-agent-scheduler", daemon=True)
        self._thread.start()

    def restart_apply(self) -> None:
        """A fresh apply loop; the old one retires at its next check (see apply_loop's generation)."""
        self._applier = threading.Thread(target=self.apply_loop, name="job-agent-apply", daemon=True)
        self._applier.start()

    def _health(self, key: str, error: Exception | dict | None) -> None:
        """Consecutive failures of the scan cycle / apply loop, with the traceback, for the on-call agent.
        ``error``: the exception being handled, or a phase error recorded by Pipeline.cycle."""
        import traceback
        try:
            h = self.p.db.get_state(key) or {}
            if error is None:
                if h.get("failures"):
                    self.p.db.set_state(key, {"failures": 0, "ok_at": iso(utcnow())})
                return
            if isinstance(error, dict):
                msg, tb = (f"{error.get('phase')}: {error.get('error')}", error.get("traceback") or "")
            else:
                msg, tb = f"{type(error).__name__}: {error}", traceback.format_exc()
            n = int(h.get("failures") or 0) + 1
            self.p.db.set_state(key, {"failures": n, "first_failed_at": h.get("first_failed_at") or iso(utcnow()),
                                      "last_failed_at": iso(utcnow()), "error": msg[:600], "traceback": tb[-6000:]})
        except Exception:
            log.exception("could not record %s", key)

    def poke(self) -> None:
        """Run a cycle as soon as possible."""
        self.p.db.set_state("next_cycle_at", iso(utcnow()))
        self._wake.set()

    def shutdown(self) -> None:
        self._exit = True
        self._wake.set()

    def apply_loop(self) -> None:
        """All browsers apply continuously while the agent is running; a scan in the background only adds
        jobs to the queue. Stops for a pause, the kill switch, an update or an AI usage limit, then resumes."""
        from .pipeline import update_pending
        self._apply_gen = getattr(self, "_apply_gen", 0) + 1
        gen = self._apply_gen
        running = lambda: (self.p.state() == "running" and not self.p.killed() and not self._exit
                           and gen == self._apply_gen)  # a restarted loop retires the old one
        while not self._exit and gen == self._apply_gen:
            try:
                if running() and not update_pending():
                    out = self.p.run_applications(100000, stop_check=lambda: not running(), keep_going=running)
                    self.p.db.set_state("last_apply", {"at": iso(utcnow()), "summary": out})
                    self._health("apply_loop_health", None)
            except Exception as e:
                log.exception("apply loop failed")
                self.p.db.log("scheduler", f"apply loop failed: {e}", "error")
                self._health("apply_loop_health", e)
            time.sleep(30)

    def _apply_between_scans(self) -> bool:
        """Keep applying between scans while the queue has jobs, instead of idling until the next scan.
        After a pass that sent nothing (only company-capped or skipped jobs left) wait 5 minutes."""
        import time
        if time.time() < getattr(self, "_idle_until", 0) or not self.p.queue(1):
            return False
        self.busy = True
        try:
            workers = max(1, int(self.p.settings.rate_limits.parallel_workers or 1))
            out = self.p.run_applications(25 * workers, stop_check=lambda: self.p.state() != "running" or self.p.killed())
        finally:
            self.busy = False
        if not out.get("attempted"):
            self._idle_until = time.time() + 300
        return True

    def loop(self) -> None:
        while not self._exit:
            try:
                state = self.p.state()
                due = parse_iso(self.p.db.get_state("next_cycle_at")) or utcnow()
                if state in ("running", "paused") and utcnow() >= due and not self.p.killed():
                    self.busy = True
                    interval = self.p.settings.scan_interval_minutes
                    self.p.db.set_state("next_cycle_at", iso(utcnow() + timedelta(minutes=interval)))
                    phase_errors = []
                    if state == "running":
                        # scanning only: the apply loop runs on its own and never waits for a scan
                        out = self.p.cycle(stop_check=lambda: self.p.state() != "running" or self.p.killed(), apply=False)
                        phase_errors = (out or {}).get("phase_errors") or []
                    else:
                        self.p.discover()
                        self.p.qualify()
                        try:  # paused: keep scoring the queue so it is ready when sending resumes
                            self.p.match_jobs()
                        except Exception as e:
                            self.p.db.log("scheduler", f"match while paused failed: {e}", "error")
                        self.p.sync()
                    self.busy = False
                    self._health("cycle_health", phase_errors[0] if phase_errors else None)
            except Exception as e:  # never let the loop die
                self.busy = False
                log.exception("cycle failed")
                self.p.db.log("scheduler", f"cycle failed: {e}", "error")
                self._health("cycle_health", e)
            self._wake.wait(30)
            self._wake.clear()
