"""How closely a job matches the candidate's actual resume, 0-100, with evidence.

Two layers:

* quick_match (no AI, every qualified job): which technologies and kinds of work the posting
  asks for, how many of them the resume shows real evidence of (experience > project > skills list),
  and whether the posting uses the candidate's strongest experience. Used to rank and to decide
  which jobs get the deeper look.
* deep_match (Claude, the most promising jobs): reads the posting against the resume and the
  candidate's interview history and returns a calibrated 0-100 score, the job needs mapped to the
  resume lines that meet them, the gaps, and a one-line "archetype" of the role.

Roles scoring 90+ are applied to first; what they have in common (insights) feeds back into
ranking and search.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from ..config import Profile

# term -> regex. Technologies and kinds of work; deliberately broader than the skills list so
# the posting's real asks are seen even when the candidate lacks them.
TERMS: dict[str, str] = {
    "C++": r"c\+\+|\bcpp\b", "C": r"\bc\b(?![+#])(?=[ ,/)])", "Python": r"python", "Java": r"\bjava\b(?!script)",
    "Go": r"\bgolang\b|\bgo\b(?= |,|/)(?!-to)", "Rust": r"\brust\b", "C#": r"c#|\.net\b", "JavaScript": r"javascript|\bnode(\.js)?\b",
    "TypeScript": r"typescript", "React": r"\breact\b", "SQL": r"\bsql\b", "PostgreSQL": r"postgres", "Kotlin": r"kotlin",
    "Scala": r"\bscala\b", "Ruby": r"\bruby\b|\brails\b", "Swift/iOS": r"\bswift\b|\bios\b", "Android": r"android",
    "Linux": r"linux|unix", "TCP/IP & networking": r"tcp|udp|network(ing| protocols| stack)|sockets?\b",
    "Multicast": r"multicast", "Multithreading & concurrency": r"multi-?thread|concurren|lock-?free|parallel programming",
    "Low latency": r"low[- ]latency|latency[- ](sensitive|critical)|microsecond|nanosecond|ultra[- ]low|<\s*1\s*ms|sub-?millisecond",
    "Real-time data": r"real[- ]time", "Market data": r"market[- ]data|\bticks?\b|quotes? feed",
    "Trading systems": r"trading (system|platform|infrastructure|engine)|order (management|routing|entry)|\boms\b|execution system",
    "Exchanges / matching engines": r"exchange(s)?\b(?! rate)|matching engine|order ?book",
    "Electronic trading / HFT": r"electronic trading|high[- ]frequency|\bhft\b|algorithmic trading|market making|quant(itative)? trading",
    "Binary protocols / serialization": r"binary protocol|serializ|\bfix\b protocol|\bfix\b engine|\bsbe\b|protobuf",
    "Systems programming": r"systems programming|kernel|memory management|performance (tuning|engineering|optimization)|profil(ing|er)",
    "Distributed systems": r"distributed (systems|computing)", "Backend services": r"back-?end|server-?side|microservice",
    "REST APIs": r"\brest(ful)?\b|\bapis?\b", "LLMs / generative AI": r"\bllms?\b|large language model|generative ai|\bgenai\b|gpt|claude",
    "AI agents": r"\bagent(s|ic)?\b|tool[- ]calling|function calling|multi-agent", "LangChain / LangGraph": r"langchain|langgraph",
    "RAG / retrieval": r"\brag\b|retrieval[- ]augmented|vector (db|database|search)|embeddings?",
    "Machine learning": r"machine learning|\bml\b|deep learning|pytorch|tensorflow", "Data pipelines": r"data pipeline|etl|airflow|spark|kafka",
    "Cloud (AWS/GCP/Azure)": r"\baws\b|\bgcp\b|azure|cloud", "Docker / Kubernetes": r"docker|kubernetes|\bk8s\b|container",
    "CI/CD & testing": r"ci/cd|continuous integration|github actions|jenkins|unit test|pytest|test automation",
    "Frontend": r"front-?end|\bcss\b|\bhtml\b|\bui\b", "Algorithms & data structures": r"algorithm|data structure",
    "Fintech / finance": r"fintech|financial|finance|bank|capital markets|brokerage|payments", "Security": r"security|cryptograph",
    "Databases": r"database|data model|mysql|nosql|mongodb|redis", "Automation / scripting": r"automat|scripting|bash",
}
PREFERRED = re.compile(r"nice to have|preferred|bonus|plus\b|desired|ideally|not required|a plus", re.I)
REQ_HEAD = re.compile(r"requirement|qualification|what you.ll need|you have|must have|about you|what we.re looking for", re.I)


def _find(term_rx: str, text: str) -> int:
    return len(re.findall(term_rx, text, re.I))


@dataclass
class Evidence:
    weight: dict[str, float]  # term -> 0..3 (3 = used in a job, 2 = project, 1 = listed only)
    lines: dict[str, str]  # term -> best resume line showing it


def resume_evidence(p: Profile) -> Evidence:
    w: dict[str, float] = {}
    lines: dict[str, str] = {}

    def see(text: str, weight: float, line: str) -> None:
        for term, rx in TERMS.items():
            if _find(rx, text):
                if weight > w.get(term, 0):
                    w[term] = weight
                    lines[term] = line[:240]

    for e in p.experience:
        for b in e.bullets:
            see(f"{e.title} {b}", 3.0, f"{e.company}: {b}")
        see(e.title, 3.0, f"{e.title}, {e.company}")
    for pr in p.projects:
        for b in pr.get("bullets", []) or []:
            see(f"{pr.get('tech', '')} {b}", 2.0, f"{pr.get('name', 'Project')}: {b}")
    see(" ".join(p.skills), 1.0, "Skills: " + ", ".join(p.skills))
    for ed in p.education:
        see(" ".join(str(v) for v in ed.model_dump().values() if v), 1.0, f"{ed.degree} {ed.field}, {ed.school}")
    if p.summary:
        see(p.summary, 1.5, "Summary: " + p.summary)
    return Evidence(w, lines)


def job_asks(description: str, title: str = "") -> dict[str, float]:
    """term -> importance in the posting (title and required sections count more)."""
    asks: dict[str, float] = {}
    pref_zone = False
    for line in re.split(r"\n|(?<=[.;•])\s+", description or ""):
        if REQ_HEAD.search(line[:80]):
            pref_zone = False
        if PREFERRED.search(line[:120]) and len(line) < 140:
            pref_zone = True
        for term, rx in TERMS.items():
            if _find(rx, line):
                weight = 0.5 if (pref_zone or PREFERRED.search(line)) else 1.0
                asks[term] = min(3.0, asks.get(term, 0) + weight)
    for term, rx in TERMS.items():
        if title and _find(rx, title):
            asks[term] = asks.get(term, 0) + 2.0
    # very generic terms carry little signal
    for generic in ("REST APIs", "Backend services", "Algorithms & data structures", "Databases", "Real-time data"):
        if generic in asks:
            asks[generic] *= 0.5
    return asks


@dataclass
class QuickMatch:
    score: float
    matched: list[dict] = field(default_factory=list)  # {"need", "evidence"}
    missing: list[str] = field(default_factory=list)
    strengths_used: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"score": self.score, "matched": self.matched, "missing": self.missing,
                "strengths_used": self.strengths_used, "method": "quick"}


def quick_match(p: Profile, title: str, description: str, level_score: float = 0.75,
                boosts: Optional[dict] = None) -> QuickMatch:
    ev = resume_evidence(p)
    asks = job_asks(description, title)
    if not asks:
        return QuickMatch(score=round(30 * level_score, 1))
    total = sum(asks.values())
    covered = sum(a * min(1.0, ev.weight.get(t, 0) / 2.0) for t, a in asks.items())
    coverage = covered / total if total else 0
    strongest = [t for t, wt in ev.weight.items() if wt >= 3.0]
    used = [t for t in strongest if t in asks]
    strength = min(1.0, len(used) / max(3, min(6, len(strongest)))) if strongest else 0
    score = 100 * (0.5 * coverage + 0.3 * strength + 0.2 * level_score)
    b = boosts or {}
    low_title = (title or "").lower()
    if any(k and k.lower() in low_title for k in b.get("title_keywords", [])):
        score += 4
    if b.get("companies") and b.get("company") and b["company"].lower() in b["companies"]:
        score += 4
    matched = sorted(({"need": t, "evidence": ev.lines.get(t, ""), "weight": round(asks[t], 1)}
                      for t in asks if ev.weight.get(t, 0) >= 1), key=lambda m: -m["weight"])
    missing = sorted((t for t in asks if ev.weight.get(t, 0) == 0 and asks[t] >= 1), key=lambda t: -asks[t])
    return QuickMatch(round(min(100.0, score), 1), matched[:12], missing[:8], used)


# ---------------------------------------------------------------- deep (Claude)
DEEP_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["score", "level", "archetype", "matches", "gaps", "why"],
    "properties": {
        "score": {"type": "integer", "minimum": 0, "maximum": 100},
        "level": {"type": "string", "enum": ["entry", "early", "mid", "senior", "unclear"]},
        "archetype": {"type": "string"},
        "matches": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                "required": ["need", "evidence"],
                                                "properties": {"need": {"type": "string"}, "evidence": {"type": "string"}}}},
        "gaps": {"type": "array", "items": {"type": "string"}},
        "why": {"type": "string"},
    },
}


def deep_prompt(facts_json: str, company: str, title: str, location: str, description: str,
                interviews: list[dict], insights: Optional[dict]) -> str:
    iv = "\n".join(f"- {i.get('company')} | {i.get('role')} | reached: {i.get('stage') or '?'} | outcome: "
                   f"{i.get('outcome') or '?'}" for i in interviews[:30]) or "(none recorded)"
    pattern = ""
    if insights and insights.get("archetypes"):
        pattern = ("Roles that previously matched this candidate best: "
                   + "; ".join(a.get("name", "") for a in insights["archetypes"][:5]) + "\n")
    return (
        f"<candidate_facts>{facts_json}</candidate_facts>\n"
        f"<interview_history>\n{iv}\n</interview_history>\n"
        f"<job_posting>Company: {company}\nTitle: {title}\nLocation: {location}\n{description[:9000]}</job_posting>\n"
        f"{pattern}"
        "Score how closely this job matches what this candidate has actually done, 0-100. Calibrate strictly:\n"
        "90-100: the job's core day-to-day work is the same kind of work as the candidate's most substantial "
        "experience (same domain, same technical problems, same main language), it is entry-level or early-career, "
        "and nearly every stated requirement is met by something on the resume.\n"
        "75-89: strong overlap with most requirements and the level fits, but the core work or domain differs somewhat, "
        "or one important requirement is missing.\n"
        "50-74: a general software role the candidate could do, with partial overlap.\n"
        "below 50: different specialty, clearly too senior, or most requirements unmet.\n"
        "Companies/roles in the interview history where the candidate advanced are evidence of what employers "
        "find credible; similar roles deserve more confidence, roles like ones that went nowhere deserve less.\n"
        "If the posting is only for students graduating in a specific term (e.g. '2027 grads', 'currently enrolled') "
        "and the candidate's graduation date doesn't fit, score below 50. "
        "A posting that asks for 1-2 years of experience still counts as early-career for this candidate (they have "
        "interviewed successfully for such roles): take off at most 5 points for that, and use level 'entry'. "
        "Salary is not a factor. level: entry (new grad/0-2 yrs), early (~2-3 yrs), mid, senior, unclear.\n"
        "archetype: 3-6 words naming the kind of role (e.g. 'C++ market data engineer').\n"
        "matches: the job's main needs, each paired with the resume line that meets it (quote or paraphrase "
        "closely; never invent). gaps: needs the resume does not show. why: one or two sentences.\n"
        "Reply with JSON only."
    )


def parse_deep(out: Optional[str]) -> Optional[dict]:
    if not out:
        return None
    try:
        d = json.loads(out)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", out, re.S)
        try:
            d = json.loads(m.group(0)) if m else None
        except json.JSONDecodeError:
            return None
    if not isinstance(d, dict) or "score" not in d:
        return None
    try:
        d["score"] = max(0, min(100, int(d["score"])))
    except (TypeError, ValueError):
        return None
    d["method"] = "claude"
    d["matches"] = [m for m in d.get("matches", []) if isinstance(m, dict)][:10]
    d["gaps"] = [str(g) for g in d.get("gaps", [])][:8]
    return d


# ---------------------------------------------------------------- insights
def term_lift(top: list[dict], rest: list[dict]) -> list[dict]:
    """Which job needs show up much more often among the best matches than among the others."""
    def freq(rows):
        c: dict[str, int] = {}
        for r in rows:
            for t in {m.get("need") for m in r.get("quick", {}).get("matched", [])}:
                c[t] = c.get(t, 0) + 1
        return c
    ft, fr = freq(top), freq(rest)
    out = []
    for t, n in ft.items():
        pt = n / max(1, len(top))
        pr = fr.get(t, 0) / max(1, len(rest))
        out.append({"need": t, "share_of_top": round(pt, 2), "share_of_rest": round(pr, 2),
                    "lift": round((pt + 0.05) / (pr + 0.05), 2)})
    return sorted(out, key=lambda x: (-x["lift"], -x["share_of_top"]))[:12]


INSIGHT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["archetypes", "why_they_fit", "title_keywords", "search_queries", "company_types", "avoid"],
    "properties": {
        "archetypes": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                   "required": ["name", "why", "example_titles"],
                                                   "properties": {"name": {"type": "string"}, "why": {"type": "string"},
                                                                  "example_titles": {"type": "array", "items": {"type": "string"}}}}},
        "why_they_fit": {"type": "string"},
        "title_keywords": {"type": "array", "items": {"type": "string"}},
        "search_queries": {"type": "array", "items": {"type": "string"}},
        "company_types": {"type": "array", "items": {"type": "string"}},
        "avoid": {"type": "array", "items": {"type": "string"}},
    },
}


def insight_prompt(facts_json: str, top: list[dict], low: list[dict], interviews: list[dict], lift: list[dict]) -> str:
    def row(r):
        dm = r.get("deep") or {}
        return (f"- {r['company']} | {r['title']} | score {dm.get('score')} | {dm.get('archetype', '')} | "
                f"fit: {'; '.join(m.get('need', '') for m in dm.get('matches', [])[:5])}")
    return (
        f"<candidate_facts>{facts_json}</candidate_facts>\n"
        "<best_matches>\n" + "\n".join(row(r) for r in top[:40]) + "\n</best_matches>\n"
        "<weak_matches>\n" + "\n".join(row(r) for r in low[:20]) + "\n</weak_matches>\n"
        "<interviews>\n" + "\n".join(f"- {i.get('company')} | {i.get('role')} | {i.get('stage')} | {i.get('outcome')}"
                                      for i in interviews[:30]) + "\n</interviews>\n"
        f"<needs_overrepresented_in_best>{json.dumps(lift)}</needs_overrepresented_in_best>\n"
        "Explain what makes the best-matching roles so analogous to this candidate's resume, so the job search can "
        "target more of them. archetypes: 2-5 kinds of role, each with why it fits (point to resume evidence) and "
        "example titles. why_they_fit: a short paragraph. title_keywords: 5-12 words or phrases that appear in "
        "titles of strong matches. search_queries: 4-8 job-search queries to find more of them (entry-level). "
        "company_types: kinds of employers where these roles are. avoid: patterns of roles that look similar but "
        "match poorly. Reply with JSON only."
    )
