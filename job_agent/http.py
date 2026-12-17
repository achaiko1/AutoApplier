"""Shared HTTP client: polite per-host rate limiting, retries, identifiable UA."""
from __future__ import annotations

import html
import re
import threading
import time
from typing import Any
from urllib.parse import urlparse

import httpx

USER_AGENT = "job-agent/0.1 (personal job search assistant; respectful polling)"

COOLDOWN_429 = 60.0  # after a 429 a host rests this long (seconds; up to 120 if it asks for longer)
MAX_429_WAIT = 5.0  # a short retry-after is simply waited out once


class RateLimited(httpx.HTTPStatusError):
    """The host asked us to slow down. Callers skip it instead of waiting.

    ``cooling`` is True when we did not even ask: the host is still resting from an earlier 429."""
    cooling = False


class Http:
    def __init__(self, rps_per_host: float = 4.0, timeout: float = 30.0):
        self.min_gap = 1.0 / max(rps_per_host, 0.1)
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()
        self._cool: dict[str, float] = {}  # host -> monotonic time it may be asked again
        self._slow: dict[str, float] = {}  # host -> gap multiplier after it rate limited us
        self.client = httpx.Client(timeout=timeout, follow_redirects=True,
                                   headers={"User-Agent": USER_AGENT, "Accept": "application/json, */*"})

    # every employer's Workday site sits behind one Cloudflare zone: requests to all of them count together,
    # so they share one slow lane (2026-12-17: a day of reading ~4,000 Workday postings from the candidate's
    # own connection was followed by Workday's Security Check on every Workday career site)
    SHARED = ((re.compile(r"(^|\.)myworkday(jobs|site)\.com$"), "*.myworkdayjobs.com", 2.5),)

    def _lane(self, host: str) -> tuple[str, float]:
        for rx, key, gap in self.SHARED:
            if rx.search(host):
                return key, gap
        return host, 0.0

    def _wait(self, url: str, min_gap: float | None = None) -> None:
        host, floor = self._lane(urlparse(url).netloc)
        gap = max((self.min_gap if min_gap is None else min_gap), floor) * self._slow.get(host, 1.0)
        with self._lock:
            now = time.monotonic()
            wait = self._last.get(host, 0) + gap - now
            self._last[host] = max(now, self._last.get(host, 0) + gap)
        if wait > 0:
            time.sleep(wait)

    def cooling(self, url: str) -> bool:
        return self._cool.get(urlparse(url).netloc, 0) > time.monotonic()

    def request(self, method: str, url: str, *, retries: int = 3, min_gap: float | None = None,
                **kw: Any) -> httpx.Response:
        last_exc: Exception | None = None
        host = urlparse(url).netloc
        req = httpx.Request(method, url)
        left = self._cool.get(host, 0) - time.monotonic()
        if left > 0:
            # A shared API (Greenhouse, Lever, ...) asked for a short rest: wait it out instead of failing
            # every remaining board. A longer rest means skipping this request.
            if left <= 130:  # (cooldowns are capped at 120 s; margin for float rounding)
                time.sleep(left)
            else:
                e = RateLimited(f"HTTP 429 (cooling down {host})", request=req, response=httpx.Response(429, request=req))
                e.cooling = True
                raise e
        for i in range(retries):
            self._wait(url, min_gap)
            try:
                r = self.client.request(method, url, **kw)
                if r.status_code == 429:
                    # Rate limited: wait briefly once, then give the host a rest and let the caller move on.
                    ra = r.headers.get("retry-after")
                    wait = float(ra) if ra and ra.isdigit() else 2 ** (i + 1)
                    if i == 0 and wait <= MAX_429_WAIT and retries > 1:
                        time.sleep(wait)
                        continue
                    with self._lock:
                        self._slow[host] = min(self._slow.get(host, 1.0) * 2, 8.0)  # ask this host less often
                        self._cool[host] = time.monotonic() + min(max(COOLDOWN_429, wait), 120)
                    raise RateLimited(f"HTTP 429 from {host}", request=r.request, response=r)
                if r.status_code in (500, 502, 503, 504):
                    ra = r.headers.get("retry-after")
                    time.sleep(min(float(ra) if ra and ra.isdigit() else 2 ** (i + 1), 60))
                    last_exc = httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
                    continue
                return r
            except (httpx.TransportError,) as e:
                last_exc = e
                time.sleep(2 ** (i + 1))
        raise last_exc or RuntimeError("request failed")

    def get_json(self, url: str, **kw: Any) -> Any:
        r = self.request("GET", url, **kw)
        r.raise_for_status()
        return r.json()

    def post_json(self, url: str, json: Any, **kw: Any) -> Any:
        r = self.request("POST", url, json=json, **kw)
        r.raise_for_status()
        return r.json()

    def get_text(self, url: str, **kw: Any) -> str:
        r = self.request("GET", url, **kw)
        r.raise_for_status()
        return r.text


_TAG = re.compile(r"<[^>]+>")
_BLOCK = re.compile(r"</?(p|div|br|li|ul|ol|h[1-6]|tr|section)[^>]*>", re.I)


def html_to_text(s: str | None) -> str:
    if not s:
        return ""
    s = html.unescape(s)  # Greenhouse double-escapes content
    s = _BLOCK.sub("\n", s)
    s = _TAG.sub("", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n\n", s)
    return s.strip()
