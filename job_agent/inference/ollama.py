"""Client for the local Ollama server. Loopback only unless the settings explicitly allow another host."""
from __future__ import annotations

import ipaddress
import logging
import threading
import time
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

import httpx

log = logging.getLogger("job_agent.ollama")


def is_loopback(endpoint: str) -> bool:
    host = (urlparse(endpoint).hostname or "").strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass
class Reply:
    text: str
    done_reason: str
    prompt_tokens: int
    gen_tokens: int
    gen_seconds: float
    load_seconds: float
    total_seconds: float

    @property
    def tok_s(self) -> float:
        return round(self.gen_tokens / self.gen_seconds, 1) if self.gen_seconds > 0 else 0.0


class OllamaError(Exception):
    pass


class Ollama:
    """``chat()`` makes one non-streaming request. Every request carries the same num_ctx and keep_alive,
    so Ollama keeps one copy of the model loaded instead of reloading it for a different context size."""

    def __init__(self, cfg, transport: Optional[httpx.BaseTransport] = None):
        if not is_loopback(cfg.endpoint) and not cfg.allow_remote_endpoint:
            raise OllamaError(f"refusing non-local Ollama endpoint {cfg.endpoint} (set allow_remote_endpoint to allow)")
        self.cfg = cfg
        self.base = cfg.endpoint.rstrip("/")
        self.client = httpx.Client(timeout=httpx.Timeout(cfg.timeout_seconds, connect=3.0), transport=transport,
                                   trust_env=False)  # never send local traffic through a proxy
        self._health = (0.0, False, "")  # (checked_at, ok, detail)
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ health / residency
    def healthy(self, max_age: float = 30.0) -> bool:
        """Server up and the model installed. Cached: a down server is re-checked at most every 30 seconds."""
        with self._lock:
            at, ok, _ = self._health
            if time.monotonic() - at < max_age:
                return ok
            ok, detail = False, ""
            try:
                r = self.client.get(self.base + "/api/tags", timeout=3.0)
                r.raise_for_status()
                names = {m.get("name") for m in r.json().get("models", [])} | {m.get("model") for m in r.json().get("models", [])}
                ok = self.cfg.model in names or f"{self.cfg.model}:latest" in names
                detail = "" if ok else f"model {self.cfg.model} not pulled (run: ollama pull {self.cfg.model})"
            except Exception as e:
                detail = f"Ollama not reachable at {self.base}: {str(e)[:120]}"
            self._health = (time.monotonic(), ok, detail)
            if not ok:
                log.info("local model unavailable: %s", detail)
            return ok

    def health_detail(self) -> str:
        return self._health[2]

    def mark_down(self, why: str) -> None:
        with self._lock:
            self._health = (time.monotonic(), False, why[:200])

    def loaded(self) -> list[dict]:
        """Models resident right now (``/api/ps``): name, size, size_vram, context_length, expires_at."""
        try:
            r = self.client.get(self.base + "/api/ps", timeout=3.0)
            r.raise_for_status()
            return [{k: m.get(k) for k in ("name", "size", "size_vram", "context_length", "expires_at")}
                    for m in r.json().get("models", [])]
        except Exception:
            return []

    def warm(self) -> bool:
        """Load the model with this app's num_ctx (an empty prompt only loads it)."""
        try:
            r = self.client.post(self.base + "/api/generate", json={
                "model": self.cfg.model, "prompt": "", "keep_alive": self.cfg.keep_alive,
                "options": {"num_ctx": self.cfg.num_ctx}}, timeout=max(120.0, self.cfg.timeout_seconds))
            return r.status_code == 200
        except Exception:
            return False

    # ------------------------------------------------------------------ inference
    def chat(self, system: str, prompt: str, num_predict: int, schema: Optional[dict] = None,
             think: Optional[str] = None, num_ctx: Optional[int] = None) -> Reply:
        body = {
            "model": self.cfg.model, "stream": False, "keep_alive": self.cfg.keep_alive,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            "options": {"num_ctx": num_ctx or self.cfg.num_ctx, "num_predict": int(num_predict),
                        "temperature": self.cfg.temperature},
        }
        th = think if think is not None else self.cfg.think
        if th:
            body["think"] = th
        if schema:
            body["format"] = schema
        t0 = time.monotonic()
        try:
            r = self.client.post(self.base + "/api/chat", json=body)
        except httpx.TimeoutException as e:
            raise OllamaError(f"timeout after {self.cfg.timeout_seconds:g}s") from e
        except httpx.HTTPError as e:
            self.mark_down(str(e))
            raise OllamaError(f"connection failed: {str(e)[:150]}") from e
        if r.status_code != 200:
            raise OllamaError(f"HTTP {r.status_code}: {r.text[:200]}")
        d = r.json()
        return Reply(text=((d.get("message") or {}).get("content") or "").strip(),
                     done_reason=d.get("done_reason") or "", prompt_tokens=int(d.get("prompt_eval_count") or 0),
                     gen_tokens=int(d.get("eval_count") or 0), gen_seconds=(d.get("eval_duration") or 0) / 1e9,
                     load_seconds=(d.get("load_duration") or 0) / 1e9, total_seconds=time.monotonic() - t0)
