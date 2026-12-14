"""Local-first routing for the tasks listed in settings ``llm.local.tasks``.

``LocalRouter.run`` returns an answer only when the local model produced one that fits the request: the prompt
fit inside num_ctx, the reply was not cut off, and a structured reply passed the schema check. Anything else
returns ``None`` with a reason, and the caller (``LLM.call``) moves on to the cloud backend."""
from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Optional

from . import schema as jschema
from . import store
from .ollama import Ollama, OllamaError
from .scheduler import Busy, GpuScheduler

log = logging.getLogger("job_agent.local_llm")

_lock = threading.Lock()
_routers: dict[str, "LocalRouter"] = {}
_scheduler: Optional[GpuScheduler] = None

# expected answer size per task (tokens), used only to decide whether a prompt fits in num_ctx
# Tasks whose output is submitted to employers (or decides what is): mapping a question, picking an option, legal
# answers, written answers, cover letters, resume bullets, and the relevance review. The local model runs none of
# them, not even when the cloud plans are out of usage: applications wait for Claude instead (2026-12-14).
NEVER_LOCAL = frozenset({"classify", "choose", "legal", "generate", "cover_letter", "tailor", "judge"})

EXPECTED_OUTPUT = {"classify": 40, "choose": 80, "legal": 80, "fit_check": 150, "deep_match": 600,
                   "generate": 300, "cover_letter": 700, "tailor": 2500, "insights": 900}


@dataclass
class LocalResult:
    text: Optional[str]
    outcome: str  # ok | down | too_long | busy | timeout | error | truncated | invalid | empty
    latency_ms: float = 0.0
    queue_ms: float = 0.0
    tok_s: float = 0.0


def scheduler(cfg) -> GpuScheduler:
    global _scheduler
    with _lock:
        if _scheduler is None:
            _scheduler = GpuScheduler(cfg.concurrency, cfg.max_queue)
        elif (_scheduler.concurrency, _scheduler.max_queue) != (cfg.concurrency, cfg.max_queue):
            _scheduler.resize(cfg.concurrency, cfg.max_queue)
        return _scheduler


def get_router(cfg, transport=None) -> Optional["LocalRouter"]:
    """The shared router for these settings, or None when local inference is off."""
    if not getattr(cfg, "enabled", False) or os.environ.get("JOB_AGENT_LOCAL_LLM", "").lower() in ("0", "off", "false"):
        return None
    k = cfg.model_dump_json()
    with _lock:
        r = _routers.get(k)
    if r is None or transport is not None:
        try:
            r = LocalRouter(cfg, transport)
        except OllamaError as e:
            log.warning("local model disabled: %s", e)
            return None
        if transport is None:
            with _lock:
                _routers.clear()  # settings changed: keep only the current router
                _routers[k] = r
    return r


def reset() -> None:
    """Forget routers and the queue (tests)."""
    global _scheduler
    from .learning import _route_cache
    with _lock:
        _routers.clear()
        _scheduler = None
    _route_cache.clear()


class LocalRouter:
    def __init__(self, cfg, transport=None):
        self.cfg = cfg
        self.client = Ollama(cfg, transport)
        self.sched = scheduler(cfg)
        self.last: Optional[LocalResult] = None  # the most recent local result (llm-bench reads it)
        try:
            store.prune()
        except Exception:
            pass

    def handles(self, task: str, cloud_limited: bool = False) -> bool:
        from .learning import routed_tasks
        if task in NEVER_LOCAL and not getattr(self.cfg, "allow_submitted_tasks", False):
            return False  # anything that ends up typed into an application is written by Claude, never locally
        return task in routed_tasks(self.cfg) or (cloud_limited and task in self.cfg.when_cloud_limited)

    def covers_cloud_limit(self) -> bool:
        return bool(self.cfg.when_cloud_limited) and self.client.healthy()

    def estimate_tokens(self, *texts: str) -> int:
        return int(sum(len(t) for t in texts) / max(1.0, self.cfg.chars_per_token)) + 32

    def fits(self, task: str, system: str, prompt: str, max_tokens: int) -> bool:
        need = self.estimate_tokens(system, prompt) + min(max_tokens, EXPECTED_OUTPUT.get(task, 400)) \
            + self.cfg.reasoning_reserve_tokens
        return need <= self.cfg.num_ctx

    def run(self, task: str, system: str, prompt: str, max_tokens: int, schema: Optional[dict] = None,
            cancel: Optional[threading.Event] = None, key: Optional[str] = None) -> LocalResult:
        res = self._run(task, system, prompt, max_tokens, schema, cancel, key)
        self.last = res
        store.record(task, "local", res.outcome, res.latency_ms, res.queue_ms, tok_s=res.tok_s,
                     validation_fail=res.outcome in ("invalid", "truncated"), queue_depth=self.sched.depth)
        if res.outcome != "ok":
            log.info("local %s not used (%s); falling back", task, res.outcome)
        return res

    def _run(self, task, system, prompt, max_tokens, schema, cancel, key, priority: Optional[int] = None) -> LocalResult:
        if not self.client.healthy():
            return LocalResult(None, "down")
        if not self.fits(task, system, prompt, max_tokens):
            return LocalResult(None, "too_long")
        prompt_est = self.estimate_tokens(system, prompt)
        num_predict = max(64, self.cfg.num_ctx - prompt_est)  # reasoning + answer share what is left
        t0 = time.monotonic()
        try:
            reply, waited, _ = self.sched.run(
                lambda: self.client.chat(system, prompt, num_predict, schema),
                priority=self.cfg.priorities.get(task, 5) if priority is None else priority,
                key=key, wait_seconds=self.cfg.queue_wait_seconds, cancel=cancel)
        except Busy as e:
            return LocalResult(None, "busy", queue_ms=(time.monotonic() - t0) * 1000)
        except OllamaError as e:
            return LocalResult(None, "timeout" if "timeout" in str(e) else "error",
                               latency_ms=(time.monotonic() - t0) * 1000)
        except Exception as e:  # never let the local path break an application
            log.warning("local %s failed: %s", task, e)
            return LocalResult(None, "error", latency_ms=(time.monotonic() - t0) * 1000)
        lat = reply.total_seconds * 1000
        base = dict(latency_ms=lat, queue_ms=waited * 1000, tok_s=reply.tok_s)
        if reply.done_reason == "length":
            return LocalResult(None, "truncated", **base)
        text = reply.text
        if not text:
            return LocalResult(None, "empty", **base)
        if schema:
            obj = jschema.parse(text)
            if obj is None or jschema.errors(obj, schema):
                return LocalResult(None, "invalid", **base)
            import json
            text = json.dumps(obj, ensure_ascii=False)
        return LocalResult(text, "ok", **base)

    def _routed(self) -> set:
        from .learning import routed_tasks
        return routed_tasks(self.cfg)

    def status(self) -> dict:
        ok = self.client.healthy()
        return {"enabled": True, "healthy": ok, "detail": self.client.health_detail(), "model": self.cfg.model,
                "endpoint": self.cfg.endpoint, "num_ctx": self.cfg.num_ctx, "think": self.cfg.think,
                "tasks": sorted(self._routed()), "concurrency": self.sched.concurrency,
                "queue_depth": self.sched.depth, "running": self.sched.running, "scheduler": dict(self.sched.stats),
                "loaded": self.client.loaded() if ok else []}
