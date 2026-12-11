"""Source plugin interface and registry.

Add a source by subclassing `Source`, decorating it with `@register`, and
importing the module in sources/__init__.py. The core never changes.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Callable, ClassVar, Iterator, Optional

from ..config import ConfigStore, Settings
from ..http import Http
from ..models import RawJob

log = logging.getLogger("job_agent.sources")

REGISTRY: dict[str, type["Source"]] = {}


def register(cls: type["Source"]) -> type["Source"]:
    REGISTRY[cls.id] = cls
    return cls


@dataclass
class SourceContext:
    http: Http
    store: ConfigStore
    settings: Settings
    # quick pre-filter so adapters can skip fetching details for irrelevant titles
    title_filter: Callable[[str], bool] = lambda t: True
    # callback for adapters that discover new ATS boards (e.g. HN comments linking Greenhouse)
    on_ats_found: Callable[[str, str, str], None] = lambda ats, slug, name: None
    max_age_days: int = 14
    stats: dict = field(default_factory=dict)


class Source:
    id: ClassVar[str]
    name: ClassVar[str]
    category: ClassVar[str] = "general"
    kind: ClassVar[str] = "api"  # api | feed | ats
    homepage: ClassVar[str] = ""
    requires_env: ClassVar[tuple[str, ...]] = ()
    default_enabled: ClassVar[bool] = True
    notes: ClassVar[str] = ""

    def __init__(self, ctx: SourceContext, options: Optional[dict] = None):
        self.ctx = ctx
        self.options = options or {}

    @classmethod
    def missing_requirements(cls) -> list[str]:
        import os
        return [k for k in cls.requires_env if not os.environ.get(k)]

    def fetch(self) -> Iterator[RawJob]:  # pragma: no cover - interface
        raise NotImplementedError


# ---------------------------------------------------------------- ATS URL recognition
ATS_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_app\?for=)?([A-Za-z0-9_-]+)(?:/jobs/(\d+))?")),
    ("greenhouse", re.compile(r"boards-api\.greenhouse\.io/v1/boards/([A-Za-z0-9_-]+)(?:/jobs/(\d+))?")),
    ("lever", re.compile(r"jobs\.(?:eu\.)?lever\.co/([A-Za-z0-9_.-]+)(?:/([0-9a-f-]{36}))?")),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)(?:/([0-9a-f-]{36}))?")),
    ("smartrecruiters", re.compile(r"jobs\.smartrecruiters\.com/([A-Za-z0-9_-]+)(?:/(\d+))?")),
    ("workday", re.compile(r"([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)(?:/job/[^?#]*?_([A-Za-z0-9-]+))?(?:[/?#]|$)")),
    ("workable", re.compile(r"apply\.workable\.com/([A-Za-z0-9_-]+)(?:/j/([A-Z0-9]+))?")),
]

_BAD_SLUGS = {"embed", "api", "v1", "jobs", "boards", "careers", "search"}


def parse_ats_url(url: str) -> Optional[tuple[str, str, Optional[str]]]:
    """Return (ats, board_slug, job_id|None) for a recognised ATS URL."""
    if not url:
        return None
    for ats, pat in ATS_PATTERNS:
        m = pat.search(url)
        if m and ats == "workday":
            return "workday", f"{m.group(1)}/{m.group(2)}/{m.group(3)}", m.group(4)
        if m and m.group(1).lower() not in _BAD_SLUGS:
            job_id = m.group(2) if m.lastindex and m.lastindex >= 2 else None
            if ats == "greenhouse" and not job_id:
                gm = re.search(r"gh_jid=(\d+)", url)
                job_id = gm.group(1) if gm else None
            return ats, m.group(1), job_id
    m = re.search(r"[?&]gh_jid=(\d+)", url)
    if m:
        return "greenhouse", "", m.group(1)  # employer-hosted Greenhouse page; slug unknown
    return None


def find_ats_urls(text: str) -> list[str]:
    urls = re.findall(r"https?://[^\s\"'<>)]+", text or "")
    return [u.rstrip(".,;") for u in urls if parse_ats_url(u)]
