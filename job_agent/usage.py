"""API usage accounting and spend guard (Anthropic tokens, SerpApi searches).

Usage is persisted in data/usage.json per day/month. Before every paid call the
guard checks the configured budget; once a limit is hit, paid features degrade
gracefully (reorder-only tailoring, open questions go to review) until the
next day.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

from .config import data_dir

# USD per million tokens (input, output). Update if pricing changes.
PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50),
          "claude-fable-5-2": (8.0, 40.0),
          "cli": (0.0, 0.0)}  # Claude Code on the user's subscription: not billed per token
_lock = threading.Lock()


def _path():
    return data_dir() / "usage.json"


def _load() -> dict:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except Exception:
        return {}


def _keys() -> tuple[str, str]:
    now = datetime.now(ZoneInfo("America/New_York"))
    return now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")


def record_llm(model: str, input_tokens: int, output_tokens: int) -> float:
    pin, pout = PRICES.get(model, (8.0, 40.0))
    cost = input_tokens / 1e6 * pin + output_tokens / 1e6 * pout
    day, month = _keys()
    with _lock:
        u = _load()
        for k in (f"day:{day}", f"month:{month}"):
            e = u.setdefault(k, {"usd": 0.0, "calls": 0, "in": 0, "out": 0, "serp": 0})
            e["usd"] = round(e["usd"] + cost, 5)
            e["calls"] += 1
            e["in"] += input_tokens
            e["out"] += output_tokens
        _path().write_text(json.dumps(u, indent=1), encoding="utf-8")
    return cost


def record_serp(n: int = 1) -> None:
    day, month = _keys()
    with _lock:
        u = _load()
        for k in (f"day:{day}", f"month:{month}"):
            e = u.setdefault(k, {"usd": 0.0, "calls": 0, "in": 0, "out": 0, "serp": 0})
            e["serp"] += n
        _path().write_text(json.dumps(u, indent=1), encoding="utf-8")


def today() -> dict:
    day, month = _keys()
    u = _load()
    return {"day": u.get(f"day:{day}", {}), "month": u.get(f"month:{month}", {})}


def llm_allowed(budget) -> bool:
    t = today()
    return t["day"].get("usd", 0) < budget.anthropic_daily_usd and t["month"].get("usd", 0) < budget.anthropic_monthly_usd


def set_serp_cap(n: int) -> None:
    """Today's search allowance worked out from the SerpApi account's remaining searches."""
    day, _ = _keys()
    with _lock:
        u = _load()
        u[f"serp_cap:{day}"] = int(n)
        for k in [k for k in u if k.startswith("serp_cap:") and k != f"serp_cap:{day}"]:
            u.pop(k)
        _path().write_text(json.dumps(u, indent=1), encoding="utf-8")


def serp_cap(budget) -> int:
    day, _ = _keys()
    auto = _load().get(f"serp_cap:{day}")
    if getattr(budget, "serpapi_auto", False) and auto is not None:
        return int(auto)
    return int(budget.serpapi_daily_searches)


def serp_left(budget) -> int:
    return max(0, serp_cap(budget) - int(today()["day"].get("serp", 0)))


def serp_allowed(budget) -> bool:
    return serp_left(budget) > 0


def get_value(key: str, default=None):
    return _load().get(key, default)


def set_value(key: str, value) -> None:
    with _lock:
        u = _load()
        u[key] = value
        _path().write_text(json.dumps(u, indent=1), encoding="utf-8")


def api_take(name: str, daily_cap: int) -> bool:
    """Count one call to a free-tier API; False once today's allowance is used (resets at midnight ET)."""
    day, _ = _keys()
    with _lock:
        u = _load()
        k = f"api:{name}:{day}"
        if int(u.get(k, 0)) >= daily_cap:
            return False
        u[k] = int(u.get(k, 0)) + 1
        for old in [x for x in u if x.startswith(f"api:{name}:") and x != k]:
            u.pop(old, None)
        _path().write_text(json.dumps(u, indent=1), encoding="utf-8")
        return True


def api_used(name: str) -> int:
    day, _ = _keys()
    return int(_load().get(f"api:{name}:{day}", 0))


def rotate(name: str, items: list, n: int) -> list:
    """The next n items of a list, continuing where the last run stopped, so every search gets its turn."""
    if not items:
        return []
    with _lock:
        u = _load()
        start = int(u.get(f"rot:{name}", 0)) % len(items)
        u[f"rot:{name}"] = (start + n) % len(items)
        _path().write_text(json.dumps(u, indent=1), encoding="utf-8")
    return [items[(start + i) % len(items)] for i in range(min(n, len(items)))]
