"""Answer cache and per-call telemetry, kept in data/inference.sqlite (separate from the job database so the
two never lock each other). Holds model answers about the candidate, so it stays in the data folder, which is
never committed."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from typing import Optional

from ..config import data_dir

_lock = threading.Lock()
_conns: dict[str, sqlite3.Connection] = {}

SCHEMA = """
CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, task TEXT, value TEXT, route TEXT, created REAL);
CREATE TABLE IF NOT EXISTS calls (
  id INTEGER PRIMARY KEY, ts REAL, task TEXT, route TEXT, outcome TEXT, latency_ms REAL, queue_ms REAL,
  prompt_tokens INTEGER, gen_tokens INTEGER, tok_s REAL, fallback INTEGER, validation_fail INTEGER, queue_depth INTEGER);
CREATE INDEX IF NOT EXISTS calls_ts ON calls(ts);
"""


def _db() -> sqlite3.Connection:
    path = str(data_dir() / "inference.sqlite")
    c = _conns.get(path)
    if c is None:
        c = sqlite3.connect(path, check_same_thread=False, timeout=10)
        c.row_factory = sqlite3.Row
        c.executescript(SCHEMA)
        c.execute("PRAGMA journal_mode=WAL")
        _conns[path] = c
    return c


def key(task: str, system: str, prompt: str, schema: Optional[dict]) -> str:
    h = hashlib.sha256()
    for part in (task, system, prompt, json.dumps(schema, sort_keys=True) if schema else ""):
        h.update(part.encode("utf-8", "replace"))
        h.update(b"\x00")
    return h.hexdigest()


def cache_get(k: str, max_age_days: float) -> Optional[dict]:
    with _lock:
        r = _db().execute("SELECT value, route, created FROM cache WHERE key=?", (k,)).fetchone()
    if r is None or time.time() - r["created"] > max_age_days * 86400:
        return None
    return {"value": r["value"], "route": r["route"]}


def cache_put(k: str, task: str, value: str, route: str) -> None:
    with _lock:
        c = _db()
        c.execute("INSERT OR REPLACE INTO cache(key, task, value, route, created) VALUES (?,?,?,?,?)",
                  (k, task, value, route, time.time()))
        c.commit()


def record(task: str, route: str, outcome: str, latency_ms: float = 0.0, queue_ms: float = 0.0,
           prompt_tokens: int = 0, gen_tokens: int = 0, tok_s: float = 0.0, fallback: bool = False,
           validation_fail: bool = False, queue_depth: int = 0) -> None:
    """One row per answer requested: route is local / claude / codex / cache; outcome ok / a failure reason."""
    try:
        with _lock:
            c = _db()
            c.execute("INSERT INTO calls(ts, task, route, outcome, latency_ms, queue_ms, prompt_tokens, gen_tokens, "
                      "tok_s, fallback, validation_fail, queue_depth) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                      (time.time(), task, route, outcome, latency_ms, queue_ms, prompt_tokens, gen_tokens, tok_s,
                       int(fallback), int(validation_fail), queue_depth))
            c.commit()
    except Exception:  # telemetry must never break an application
        pass


def prune(days: int = 14, cache_days: int = 30) -> None:
    with _lock:
        c = _db()
        c.execute("DELETE FROM calls WHERE ts < ?", (time.time() - days * 86400,))
        c.execute("DELETE FROM cache WHERE created < ?", (time.time() - cache_days * 86400,))
        c.commit()


def _p(values: list[float], q: float) -> Optional[float]:
    if not values:
        return None
    v = sorted(values)
    return round(v[min(len(v) - 1, int(round(q * (len(v) - 1))))], 1)


def summary(hours: float = 24) -> dict:
    """Local vs cloud counts, latency (avg / p95), tokens per second, cache hits, fallbacks, validation failures."""
    with _lock:
        rows = [dict(r) for r in _db().execute("SELECT * FROM calls WHERE ts >= ?", (time.time() - hours * 3600,))]
    by_route: dict = {}
    by_task: dict = {}
    for r in rows:
        for bucket, name in ((by_route, r["route"]), (by_task, r["task"])):
            b = bucket.setdefault(name, {"calls": 0, "ok": 0, "_lat": [], "_tps": [], "_q": []})
            b["calls"] += 1
            b["ok"] += r["outcome"] == "ok"
            if r["outcome"] == "ok" and r["route"] != "cache":
                b["_lat"].append(r["latency_ms"])
                b["_q"].append(r["queue_ms"])
                if r["tok_s"]:
                    b["_tps"].append(r["tok_s"])

    def fin(b: dict) -> dict:
        lat, tps, q = b.pop("_lat"), b.pop("_tps"), b.pop("_q")
        return b | {"avg_ms": round(sum(lat) / len(lat), 1) if lat else None, "p95_ms": _p(lat, 0.95),
                    "avg_queue_ms": round(sum(q) / len(q), 1) if q else None,
                    "tok_s": round(sum(tps) / len(tps), 1) if tps else None}

    answered = [r for r in rows if r["outcome"] == "ok"]
    local_tries = [r for r in rows if r["route"] == "local"]
    return {
        "hours": hours, "requests": len(rows),
        "answered": len(answered),
        "local_answers": sum(r["route"] == "local" for r in answered),
        "cloud_answers": sum(r["route"] in ("claude", "codex", "api", "cloud") for r in answered),
        "cache_hits": sum(r["route"] == "cache" for r in answered),
        "cache_hit_rate": round(sum(r["route"] == "cache" for r in answered) / len(answered), 3) if answered else None,
        "fallbacks": sum(r["fallback"] for r in rows),
        "fallback_rate": round(sum(r["outcome"] != "ok" for r in local_tries) / len(local_tries), 3) if local_tries else None,
        "validation_failures": sum(r["validation_fail"] for r in rows),
        "max_queue_depth": max((r["queue_depth"] for r in rows), default=0),
        "by_route": {k: fin(v) for k, v in by_route.items()},
        "by_task": {k: fin(v) for k, v in by_task.items()},
    }
