"""Title normalization and role-family matching.

Matching is by role pattern, not exact strings, so "SWE, Backend (New Grad)",
"Software Development Engineer I" and "Engineer, Platform Infrastructure" all
match. Families and extra phrases are editable in settings.titles.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from ..models import norm_text

ABBREV = [
    (r"\bmember of (the )?technical staff\b", "mts software engineer"),
    (r"\bsr\b\.?", "senior"), (r"\bjr\b\.?", "junior"), (r"\bswe\b", "software engineer"),
    (r"\bsde\b", "software development engineer"), (r"\bsdet\b", "software development engineer in test"),
    (r"\beng\b", "engineer"), (r"\bdev\b", "developer"), (r"\bml\b", "machine learning"),
    (r"\bmle\b", "machine learning engineer"), (r"\bsre\b", "site reliability engineer"),
    (r"\bqa\b", "quality assurance"), (r"\bfe\b", "frontend"), (r"\bbe\b", "backend"),
    (r"\bfront end\b", "frontend"), (r"\bback end\b", "backend"), (r"\bfull stack\b", "fullstack"),
    (r"\bfull-stack\b", "fullstack"), (r"\bgen ai\b", "generative ai"), (r"\bgenai\b", "generative ai"),
    (r"\bquant\b", "quantitative"), (r"\bc\+\+", "cpp"), (r"\bgolang\b", "go"), (r"\bnew graduate\b", "new grad"),
    (r"\bentry-level\b", "entry level"), (r"\bfde\b", "forward deployed engineer"),
]

ROLE_NOUN = r"(engineer|engineering|developer|programmer|development engineer)"

# (family, fit, regex over normalized title). First match wins; order = preference.
DEFAULT_FAMILIES: list[tuple[str, float, str]] = [
    ("software", 1.0, rf"\bsoftware (development )?{ROLE_NOUN}\b|\bsoftware engineer\b|\bsoftware developer\b"),
    ("software", 1.0, rf"\b(backend|frontend|fullstack|application|applications|api|product|integration|integrations|"
                      rf"platform|infrastructure|systems?|distributed systems|founding|web|mobile|ios|android|"
                      rf"cloud|tools|developer tools|core|server) (software )?{ROLE_NOUN}\b"),
    ("language", 1.0, rf"\b(cpp|c|python|java|go|rust|typescript|javascript|node|react|scala|kotlin|c#|net) "
                      rf"(software )?{ROLE_NOUN}\b"),
    ("trading", 1.0, rf"\b(trading|trading systems|trading technology|low latency|exchange|exchange systems|market data|"
                     rf"execution|execution systems|electronic trading|financial software|fintech|quantitative software|"
                     rf"quantitative) (software )?{ROLE_NOUN}\b|\bquantitative (developer|engineer|software engineer)\b"
                     rf"|\btrading technology analyst\b|\bquant(itative)? dev\b"),
    ("ai_ml", 0.95, rf"\b(ai|applied ai|agentic ai|generative ai|llm|rag|machine learning|ml infrastructure|mlops|"
                    rf"ai automation|ai implementation|ai integration|ai solutions|ai software|ai application|ai agent|"
                    rf"deep learning|nlp|computer vision|prompt|ai platform|applied machine learning)"
                    rf" ([a-z]+ )?{ROLE_NOUN}\b|\bforward deployed (software )?engineer\b|\bai forward deployed\b"),
    ("data", 0.85, rf"\b(data|analytics|big data|data platform|data infrastructure) {ROLE_NOUN}\b"),
    ("devops", 0.85, rf"\b(devops|site reliability|reliability|cloud|cloud infrastructure|automation|build|release|"
                     rf"security software|test automation|quality assurance automation|quality engineering) {ROLE_NOUN}\b"
                     rf"|\bsoftware development engineer in test\b|\bquality assurance automation\b"),
    ("solutions", 0.7, rf"\b(technical solutions|solutions|technical implementation|implementation|sales engineer|"
                       rf"application support|production support|technical support|customer) {ROLE_NOUN}\b"
                       rf"|\btechnical consultant\b|\btechnology (analyst|associate)\b"
                       rf"|\btechnical business analyst\b"),
    ("data_analyst", 0.45, r"\bdata analyst\b"),
    ("generic_engineer", 0.75, rf"^(associate |junior |entry level |graduate |new grad )?{ROLE_NOUN}( (i|1))?\b"),
]

DEFAULT_EXCLUDE = [
    "senior", "staff", "principal", "lead", "manager", "management", "director", "head of", "vice president", "vp",
    "chief", "architect", "distinguished", "fellow", "iii", "iv", "level 3", "level iii", "l5", "l6", "e5", "e6",
    "recruiter", "sales representative", "account executive", "marketing", "professor", "postdoc", "phd",
    "mechanical", "electrical", "civil", "chemical", "hardware", "rf engineer", "asic", "fpga", "analog",
    "structural", "manufacturing", "process engineer", "field service", "technician", "nurse", "help desk",
    "service desk", "desktop support", "it support", "supervisor", "superintendent",
]
HIGH_LEVEL = re.compile(r"\b(engineer|developer|sde|swe)( (iii|iv|v|3|4|5))\b|\b(level|grade) ?(3|4|5|iii|iv)\b")

POSITIVE_LEVEL = re.compile(r"\b(new grad|junior|entry level|associate|graduate|early career|engineer (i|1)|"
                            r"developer (i|1)|university|campus|rotational|apprentice|level 1|level i|"
                            r"(i|1)$|2026|2027)\b")
LEVEL_II = re.compile(r"\b(ii|2|level 2|level ii)\b$|\b(engineer|developer) (ii|2)\b|\bintermediate\b|\bmid[- ]level\b")
INTERN = re.compile(r"\b(intern|internship|co op|coop|summer analyst)\b")


def normalize_title(title: str) -> str:
    t = (title or "").lower().replace("–", "-").replace("—", "-")
    for pat, rep in ABBREV:
        t = re.sub(pat, rep, t)
    t = norm_text(t.replace("c#", "csharp")).replace("csharp", "c#")
    return t


@dataclass
class TitleMatch:
    family: Optional[str]
    fit: float
    excluded_by: Optional[str]
    level_hint: str  # "entry" | "level2" | "intern" | "unspecified"


class TitleMatcher:
    def __init__(self, families: dict[str, list[str]] | None = None, exclude: list[str] | None = None,
                 extra_patterns: list[str] | None = None):
        self.rules = [(f, fit, re.compile(rx)) for f, fit, rx in DEFAULT_FAMILIES]
        # user phrases: {"family": ["phrase", ...]} -> exact-phrase matches with fit 0.95
        for fam, phrases in (families or {}).items():
            for ph in phrases:
                p = normalize_title(ph)
                if p:
                    self.rules.insert(0, (fam, 0.95, re.compile(r"\b" + re.escape(p) + r"\b")))
        for rx in extra_patterns or []:
            self.rules.append(("custom", 0.8, re.compile(rx)))
        ex = exclude if exclude else DEFAULT_EXCLUDE
        self.exclude = [(w, re.compile(r"\b" + re.escape(normalize_title(w)) + r"\b")) for w in ex if normalize_title(w)]

    def match(self, title: str) -> TitleMatch:
        t = normalize_title(title)
        level = ("intern" if INTERN.search(t) else "entry" if POSITIVE_LEVEL.search(t)
                 else "level2" if LEVEL_II.search(t) else "unspecified")
        if HIGH_LEVEL.search(t):
            return TitleMatch(None, 0.0, "level 3+", level)
        for word, rx in self.exclude:
            if rx.search(t):
                # "lead" inside "lead generation" etc. is rare in engineering titles; keep strict.
                return TitleMatch(None, 0.0, word, level)
        for fam, fit, rx in self.rules:
            if rx.search(t):
                return TitleMatch(fam, fit, None, level)
        return TitleMatch(None, 0.0, None, level)

    def quick_filter(self, title: str) -> bool:
        """Cheap check used by adapters before fetching details."""
        m = self.match(title)
        return m.family is not None
