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


def serp_allowed(budget) -> bool:
    return today()["day"].get("serp", 0) < budget.serpapi_daily_searches
