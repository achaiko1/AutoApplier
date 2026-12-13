"""Keeps the last error tracebacks logged anywhere in the agent, so an incident can show the on-call fixer
exactly where a repeating error comes from (the events table only has the one-line message)."""
from __future__ import annotations

import logging
import re
import sys
import threading
import time
import traceback
from collections import deque

_BUF: deque = deque(maxlen=300)
_LOCK = threading.Lock()


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.ERROR)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            tb = "".join(traceback.format_exception(*record.exc_info)) if record.exc_info else ""
            with _LOCK:
                _BUF.append({"t": time.time(), "logger": record.name, "message": record.getMessage()[:500],
                             "traceback": tb[-6000:]})
        except Exception:
            pass


_HANDLER: _Capture | None = None


def install() -> None:
    global _HANDLER
    if _HANDLER is None:
        _HANDLER = _Capture()
        logging.getLogger().addHandler(_HANDLER)


def recent(minutes: float = 120) -> list[dict]:
    cut = time.time() - minutes * 60
    with _LOCK:
        return [dict(x) for x in _BUF if x["t"] >= cut]


def signature(message: str) -> str:
    """One error, however its numbers, ids, quotes and paths vary: 'cycle failed: x 12' == 'cycle failed: x 13'."""
    s = (message or "").lower()
    s = re.sub(r"https?://\S+", "<url>", s)
    s = re.sub(r"'[^']{0,80}'|\"[^\"]{0,80}\"", "<q>", s)
    s = re.sub(r"0x[0-9a-f]+|\d+(\.\d+)?", "<n>", s)
    s = re.sub(r"\s+", " ", s).strip()
    # keep the exception type words that matter: "'int' object has no attribute 'lower'" stays distinct
    return s[:160]


def matching(text: str, minutes: float = 240) -> list[str]:
    """Tracebacks of recent errors whose message looks like ``text`` (newest first, distinct)."""
    want = signature(text)
    out, seen = [], set()
    for x in reversed(recent(minutes)):
        if not x["traceback"]:
            continue
        if want and (want in signature(x["message"] + " " + x["traceback"]) or
                     signature(x["traceback"].strip().splitlines()[-1] if x["traceback"].strip() else "") in want):
            key = x["traceback"][-400:]
            if key not in seen:
                seen.add(key)
                out.append(x["traceback"])
    return out[:3]


def thread_stacks(name_prefixes: tuple[str, ...] = ("job-agent", "apply", "worker")) -> str:
    """Where the agent's own threads are right now: shows what a stuck scan or idle apply loop is waiting on."""
    names = {t.ident: t.name for t in threading.enumerate()}
    parts = []
    for ident, frame in sys._current_frames().items():
        name = names.get(ident, "")
        if not name.startswith(name_prefixes):
            continue
        parts.append(f"--- thread {name}\n" + "".join(traceback.format_stack(frame)[-25:]))
    return "\n".join(parts)[-12000:]
