"""How the local model gets better at this candidate's applications over time, without retraining it.

1. Answer memory: answers that Claude gave and that passed the app's checks are kept, with the question.
   When the local model meets a similar question, the closest few go into its prompt as examples.
   Only Claude's answers are used as examples, never the local model's own, so it can't teach itself mistakes.
2. Shadow checks: when Claude makes a call the local model could make (fit check, resume match, option pick,
   field classification, eligibility answer), the local model makes it too in the background, at the lowest
   GPU priority, and the two answers are compared. Local answers are also spot-checked against Claude now
   and then (``shadow_cloud_rate``).
3. Routing by results: a task moves to the GPU once it has at least ``min_samples`` comparisons with
   ``promote_at`` agreement or better, and moves back to Claude if a local task falls below ``demote_at``.

Everything lives in data/inference.sqlite (never committed)."""
from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
from typing import Any, Callable, Optional

from . import store

log = logging.getLogger("job_agent.learning")

STOP = {"the", "a", "an", "you", "your", "do", "are", "is", "of", "to", "in", "for", "and", "or", "have", "what",
        "this", "at", "on", "with", "be", "please", "if", "any", "our", "we", "us", "will", "can", "how"}


def _same_choice(a: dict, b: dict, key: str) -> bool:
    x, y = a.get(key), b.get(key)
    return sorted(x) == sorted(y) if isinstance(x, list) and isinstance(y, list) else x == y


# how two structured answers to the same prompt are compared: True = agree
COMPARE: dict[str, Callable[[dict, dict], bool]] = {
    "fit_check": lambda a, b: bool(a.get("apply")) == bool(b.get("apply")),
    "deep_match": lambda a, b: abs(float(a.get("score", -100)) - float(b.get("score", 100))) <= 10,
    "choose": lambda a, b: _same_choice(a, b, "choice"),
    "classify": lambda a, b: a.get("rule") == b.get("rule"),
    "legal": lambda a, b: _same_choice(a, b, "answer"),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS examples (id INTEGER PRIMARY KEY, task TEXT, question TEXT, qwords TEXT, options TEXT,
  answer TEXT, source TEXT, ts REAL, UNIQUE(task, question, options));
CREATE TABLE IF NOT EXISTS agreement (id INTEGER PRIMARY KEY, ts REAL, task TEXT, agree INTEGER, direction TEXT);
CREATE INDEX IF NOT EXISTS agreement_task ON agreement(task, id);
"""
_ready: set[str] = set()
_shadow_lock = threading.Semaphore(1)  # at most one background comparison at a time
_route_cache: dict[str, tuple[float, set]] = {}
SYNC = False  # tests: run background comparisons inline


def _db():
    c = store._db()
    path = c.execute("PRAGMA database_list").fetchone()[2]
    if path not in _ready:
        c.executescript(SCHEMA)
        _ready.add(path)
    return c


def words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9+#]+", (text or "").lower()) if w not in STOP and len(w) > 1}


# ------------------------------------------------------------------ answer memory
def remember(task: str, question: str, options: list[str], answer: Any, source: str = "claude") -> None:
    if not question or answer in (None, "", [], "NO_ANSWER"):
        return
    try:
        with store._lock:
            c = _db()
            c.execute("INSERT OR REPLACE INTO examples(task, question, qwords, options, answer, source, ts) "
                      "VALUES (?,?,?,?,?,?,?)",
                      (task, question[:500], " ".join(sorted(words(question))), json.dumps(sorted(options or [])),
                       json.dumps(answer, ensure_ascii=False)[:1500], source, time.time()))
            c.commit()
    except Exception:
        log.debug("remember failed", exc_info=True)


def similar(task: str, question: str, options: list[str], k: int = 3, min_score: float = 0.5) -> list[dict]:
    """The k remembered answers whose questions are closest to this one (word overlap; options must match
    for multiple choice, so an example never points at an option this form doesn't have)."""
    q = words(question)
    if not q or k <= 0:
        return []
    opts = json.dumps(sorted(options or []))
    with store._lock:
        rows = _db().execute("SELECT question, qwords, options, answer FROM examples WHERE task=? "
                             "ORDER BY id DESC LIMIT 2000", (task,)).fetchall()
    scored = []
    for r in rows:
        if options and r["options"] != opts:
            continue
        w = set(r["qwords"].split())
        s = len(q & w) / len(q | w) if q | w else 0
        if s >= min_score and r["question"] != question:
            scored.append((s, r))
    scored.sort(key=lambda x: -x[0])
    return [{"question": r["question"], "answer": json.loads(r["answer"])} for _, r in scored[:k]]


def examples_block(task: str, question: str, options: list[str], k: int) -> str:
    ex = similar(task, question, options, k)
    if not ex:
        return ""
    lines = [f"- Q: {e['question'][:200]}\n  A: {json.dumps(e['answer'], ensure_ascii=False)[:400]}" for e in ex]
    return ("<earlier_answers>Answers this candidate already gave to similar questions (use them for consistency; "
            "the facts still decide):\n" + "\n".join(lines) + "</earlier_answers>\n")


# ------------------------------------------------------------------ agreement
def record(task: str, agree: bool, direction: str) -> None:
    try:
        with store._lock:
            c = _db()
            c.execute("INSERT INTO agreement(ts, task, agree, direction) VALUES (?,?,?,?)",
                      (time.time(), task, int(agree), direction))
            c.commit()
        _route_cache.clear()
    except Exception:
        log.debug("agreement record failed", exc_info=True)


def compare(task: str, local_text: Optional[str], cloud_text: Optional[str]) -> Optional[bool]:
    fn = COMPARE.get(task)
    if fn is None or not local_text or not cloud_text:
        return None
    try:
        a, b = json.loads(local_text), json.loads(cloud_text)
        return bool(fn(a, b)) if isinstance(a, dict) and isinstance(b, dict) else None
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def agreement(task: str, window: int = 100) -> tuple[int, Optional[float]]:
    with store._lock:
        rows = _db().execute("SELECT agree FROM agreement WHERE task=? ORDER BY id DESC LIMIT ?", (task, window)).fetchall()
    n = len(rows)
    return n, (round(sum(r["agree"] for r in rows) / n, 3) if n else None)


def routed_tasks(lc) -> set[str]:
    """The tasks the local model handles now: the configured ones, plus those it has earned, minus those it lost."""
    tasks = set(lc.tasks)
    ln = lc.learning
    if not (ln.enabled and ln.auto_route):
        return tasks
    key = f"{sorted(tasks)}|{ln.model_dump_json()}"
    hit = _route_cache.get(key)
    if hit and time.monotonic() - hit[0] < 300:
        return hit[1]
    out = set(tasks)
    try:
        for task in COMPARE:
            n, rate = agreement(task, ln.window)
            if n < ln.min_samples or rate is None:
                continue
            if task not in tasks and rate >= ln.promote_at:
                out.add(task)
            elif task in tasks and rate < ln.demote_at:
                out.discard(task)
    except Exception:
        log.debug("routing by agreement failed", exc_info=True)
    _route_cache[key] = (time.monotonic(), out)
    return out


def status(lc) -> dict:
    ln = lc.learning
    now = routed_tasks(lc)
    tasks = {}
    for task in COMPARE:
        n, rate = agreement(task, ln.window)
        tasks[task] = {"checks": n, "agreement": rate, "on_gpu": task in now, "configured": task in lc.tasks}
    with store._lock:
        ex = {r["task"]: r["n"] for r in _db().execute("SELECT task, count(*) n FROM examples GROUP BY task")}
    return {"enabled": ln.enabled, "auto_route": ln.auto_route, "min_samples": ln.min_samples,
            "promote_at": ln.promote_at, "demote_at": ln.demote_at, "tasks": tasks, "examples": ex,
            "on_gpu": sorted(now)}


# ------------------------------------------------------------------ background comparisons
def _background(fn: Callable[[], None]) -> None:
    if SYNC:
        fn()
        return
    if not _shadow_lock.acquire(blocking=False):
        return  # one comparison already running: skip this one rather than pile up work

    def run():
        try:
            fn()
        except Exception:
            log.debug("shadow comparison failed", exc_info=True)
        finally:
            _shadow_lock.release()
    threading.Thread(target=run, name="llm-shadow", daemon=True).start()


def shadow_local(router, system: str, task: str, local_prompt: str, max_tokens: int, schema: dict,
                 cloud_text: str) -> None:
    """Claude answered: let the local model answer the same prompt at the lowest priority and compare."""
    if task not in COMPARE or router is None or not router.client.healthy() or router.sched.depth > 0:
        return

    def go():
        res = router._run(task, system, local_prompt, max_tokens, schema, None, None, priority=99)
        agree = compare(task, res.text, cloud_text)
        if agree is not None:
            record(task, agree, "local_vs_cloud")
    _background(go)


def shadow_cloud(backend, task: str, prompt: str, max_tokens: int, effort: str, schema: dict, local_text: str,
                 rate: float) -> None:
    """The local model answered: now and then, ask Claude the same and compare."""
    if task not in COMPARE or backend is None or random.random() >= rate:
        return

    def go():
        cloud = backend.call(prompt, max_tokens, effort, schema)
        agree = compare(task, local_text, cloud)
        if agree is not None:
            record(task, agree, "spot_check")
    _background(go)
