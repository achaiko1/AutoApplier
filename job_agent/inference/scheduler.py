"""One GPU queue shared by every browser worker.

* bounded concurrency: at most ``concurrency`` requests on the GPU at once
* priorities: lower number runs first (a browser waiting on a form answer beats background scoring)
* backpressure: past ``max_queue`` waiting requests, new ones are refused at once (the caller uses the cloud)
* deadlines / cancellation: a request gives up its place when it waited too long or its cancel event is set
* deduplication: identical requests in flight share one GPU run
"""
from __future__ import annotations

import heapq
import itertools
import threading
import time
from typing import Any, Callable, Optional


class Busy(Exception):
    """Queue full, waited too long, or cancelled. The caller falls back to the cloud."""


class _Ticket:
    __slots__ = ("priority", "seq", "event", "admitted", "dropped")

    def __init__(self, priority: int, seq: int):
        self.priority, self.seq = priority, seq
        self.event = threading.Event()
        self.admitted = False
        self.dropped = False

    def __lt__(self, other: "_Ticket") -> bool:
        return (self.priority, self.seq) < (other.priority, other.seq)


class _Shared:
    def __init__(self):
        self.done = threading.Event()
        self.result: Any = None
        self.error: Optional[BaseException] = None


class GpuScheduler:
    def __init__(self, concurrency: int = 1, max_queue: int = 32):
        self.concurrency = max(1, int(concurrency))
        self.max_queue = max(0, int(max_queue))
        self._lock = threading.Lock()
        self._heap: list[_Ticket] = []
        self._running = 0
        self._seq = itertools.count()
        self._inflight: dict[str, _Shared] = {}
        self.stats = {"run": 0, "deduped": 0, "rejected": 0, "expired": 0, "max_depth": 0}

    # ------------------------------------------------------------------ state
    @property
    def depth(self) -> int:
        with self._lock:
            return sum(not t.dropped for t in self._heap)

    @property
    def running(self) -> int:
        return self._running

    def resize(self, concurrency: int, max_queue: int) -> None:
        with self._lock:
            self.concurrency = max(1, int(concurrency))
            self.max_queue = max(0, int(max_queue))
            self._admit_locked()

    # ------------------------------------------------------------------ core
    def _admit_locked(self) -> None:
        while self._running < self.concurrency and self._heap:
            t = heapq.heappop(self._heap)
            if t.dropped:
                continue
            t.admitted = True
            self._running += 1
            t.event.set()

    def _release(self) -> None:
        with self._lock:
            self._running -= 1
            self._admit_locked()

    def _acquire(self, priority: int, wait_seconds: float, cancel: Optional[threading.Event]) -> float:
        """Wait for a GPU slot; returns seconds spent queued. Raises Busy."""
        t0 = time.monotonic()
        with self._lock:
            if self._running < self.concurrency and not any(not t.dropped for t in self._heap):
                self._running += 1
                return 0.0
            if sum(not t.dropped for t in self._heap) >= self.max_queue:
                self.stats["rejected"] += 1
                raise Busy("GPU queue full")
            ticket = _Ticket(priority, next(self._seq))
            heapq.heappush(self._heap, ticket)
            self.stats["max_depth"] = max(self.stats["max_depth"], len(self._heap))
        deadline = t0 + wait_seconds
        while True:
            if ticket.event.wait(timeout=min(0.25, max(0.0, deadline - time.monotonic()))):
                return time.monotonic() - t0
            if (cancel is not None and cancel.is_set()) or time.monotonic() >= deadline:
                with self._lock:
                    if ticket.admitted:  # got the slot at the last moment: take it
                        return time.monotonic() - t0
                    ticket.dropped = True
                    self.stats["expired"] += 1
                raise Busy("cancelled" if cancel is not None and cancel.is_set() else "waited too long for the GPU")

    def run(self, fn: Callable[[], Any], priority: int = 5, key: Optional[str] = None, wait_seconds: float = 90.0,
            cancel: Optional[threading.Event] = None) -> tuple[Any, float, bool]:
        """Run ``fn`` on a GPU slot. Returns (result, seconds queued, deduped)."""
        if key is not None:
            with self._lock:
                shared = self._inflight.get(key)
                owner = shared is None
                if owner:
                    shared = self._inflight[key] = _Shared()
            if not owner:
                self.stats["deduped"] += 1
                t0 = time.monotonic()
                if not shared.done.wait(timeout=wait_seconds + 300):
                    raise Busy("duplicate request did not finish")
                if shared.error is not None:
                    raise shared.error
                return shared.result, time.monotonic() - t0, True
        try:
            waited = self._acquire(priority, wait_seconds, cancel)
            try:
                self.stats["run"] += 1
                result = fn()
            finally:
                self._release()
            if key is not None:
                shared.result = result
            return result, waited, False
        except BaseException as e:
            if key is not None:
                shared.error = e
            raise
        finally:
            if key is not None:
                with self._lock:
                    self._inflight.pop(key, None)
                shared.done.set()
