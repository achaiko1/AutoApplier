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
        n = self.p.db.recover_interrupted()
        if n:
            log.warning("recovered %d interrupted attempts", n)
        self._thread = threading.Thread(target=self.loop, name="job-agent-scheduler", daemon=True)
        self._thread.start()

    def poke(self) -> None:
        """Run a cycle as soon as possible."""
        self.p.db.set_state("next_cycle_at", iso(utcnow()))
        self._wake.set()

    def shutdown(self) -> None:
        self._exit = True
        self._wake.set()

    def loop(self) -> None:
        while not self._exit:
            try:
                state = self.p.state()
                due = parse_iso(self.p.db.get_state("next_cycle_at")) or utcnow()
                if state in ("running", "paused") and utcnow() >= due and not self.p.killed():
                    self.busy = True
                    interval = self.p.settings.scan_interval_minutes
                    self.p.db.set_state("next_cycle_at", iso(utcnow() + timedelta(minutes=interval)))
                    if state == "running":
                        self.p.cycle(stop_check=lambda: self.p.state() != "running" or self.p.killed())
                    else:
                        self.p.discover()
                        self.p.qualify()
                        self.p.sync()
                    self.busy = False
            except Exception as e:  # never let the loop die
                self.busy = False
                log.exception("cycle failed")
                self.p.db.log("scheduler", f"cycle failed: {e}", "error")
            self._wake.wait(30)
            self._wake.clear()
