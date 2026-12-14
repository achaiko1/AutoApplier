"""Per-role resume tailoring that never changes what the candidate did.

What may change: the summary's wording, the order of skills, the order and
wording of bullets, the order of projects.
What may not: employers, titles, dates, schools, numbers/metrics, technologies,
or the set of skills. Every rewritten bullet is checked programmatically:
  * all numbers in the rewrite appear in the original bullet, and vice versa
  * every technology term in the rewrite appears somewhere in the original resume
  * no new capitalized proper nouns (companies, products) are introduced
Any bullet that fails falls back to the original wording. Without an LLM the
tailoring is reorder-only (still role-specific, and trivially truthful).
"""
from __future__ import annotations

import difflib
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from ..apply.pdf import Doc
from ..config import Profile, data_dir
from ..models import norm_text
from .resume import SKILL_VOCAB

log = logging.getLogger("job_agent.tailor")

TAILOR_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["summary", "skills_order", "experience", "projects_order"],
    "properties": {
        "summary": {"type": "string"},
        "skills_order": {"type": "array", "items": {"type": "string"}},
        "experience": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["index", "bullets"],
            "properties": {"index": {"type": "integer"},
                           "bullets": {"type": "array", "items": {
                               "type": "object", "additionalProperties": False, "required": ["source", "text"],
                               "properties": {"source": {"type": "integer"}, "text": {"type": "string"}}}}}}},
        "projects_order": {"type": "array", "items": {"type": "integer"}},
    },
}


@dataclass
class Tailored:
    summary: str
    skills: list[str]
    experience: list[dict]  # [{company,title,start,end,location,bullets:[str]}]
    projects: list[dict]
    method: str  # "llm" | "reorder"
    changes: list[str] = field(default_factory=list)
    coverage: dict = field(default_factory=dict)  # posting keyword match before/after


def _keywords(text: str) -> set[str]:
    return set(norm_text(text).split())


def _score(text: str, jd_words: set[str]) -> float:
    w = _keywords(text)
    return len(w & jd_words) / (len(w) ** 0.5 + 1)


NUM = re.compile(r"\d+(?:\.\d+)?")


def _tech_terms(text: str) -> set[str]:
    found = set()
    for s in SKILL_VOCAB + ["TCP", "UDP", "multicast", "LangGraph", "Streamlit", "Pydantic", "JIRA",
                            "GitHub Actions", "AST", "PDF", "SEO", "API", "APIs", "CI", "Q&A"]:
        if re.search(r"(?<![A-Za-z])" + re.escape(s) + r"(?![A-Za-z])", text, re.I):
            found.add(s.lower())
    return found


# What resume screeners (ATS keyword match, AI screeners) look for besides named technologies
CONCEPTS = ["distributed systems", "system design", "microservices", "REST", "APIs", "backend", "frontend", "full stack",
            "data structures", "algorithms", "object-oriented", "unit testing", "testing", "CI/CD", "agile", "scrum",
            "cloud", "low-latency", "high-performance", "performance", "scalable", "scalability", "concurrency",
            "multithreading", "data pipelines", "ETL", "machine learning", "deep learning", "NLP", "computer vision",
            "data analysis", "statistics", "debugging", "code review", "version control", "Linux", "networking",
            "databases", "SQL", "automation", "trading systems", "market data", "real-time", "production",
            "architecture", "design", "documentation", "collaboration", "communication", "problem solving"]


def posting_keywords(jd: str) -> list[str]:
    """Skills and concepts the posting names, most-mentioned first (what a keyword screener scores on)."""
    hits = []
    for term in SKILL_VOCAB + CONCEPTS:
        n = len(re.findall(r"(?<![A-Za-z0-9+#])" + re.escape(term) + r"(?![A-Za-z0-9+#])", jd or "", re.I))
        if n:
            hits.append((n, term))
    seen, out = set(), []
    for n, t in sorted(hits, key=lambda x: -x[0]):
        if t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


def keyword_coverage(jd: str, text: str) -> tuple[float, list[str], list[str]]:
    """Share of the posting's keywords that appear in `text`, and which ones are present / missing."""
    kws = posting_keywords(jd)
    if not kws:
        return 1.0, [], []
    have = [k for k in kws if re.search(r"(?<![A-Za-z0-9+#])" + re.escape(k) + r"(?![A-Za-z0-9+#])", text or "", re.I)]
    return len(have) / len(kws), have, [k for k in kws if k not in have]


def _proper_nouns(text: str) -> set[str]:
    return {w for w in re.findall(r"\b[A-Z][a-zA-Z]{2,}\b", text)}


def validate_bullet(original: str, rewrite: str, resume_text: str) -> Optional[str]:
    """Return None if the rewrite is faithful, else the reason it was rejected."""
    if not rewrite or len(rewrite) > max(400, int(len(original) * 1.4)):
        return "length"
    if sorted(NUM.findall(original)) != sorted(NUM.findall(rewrite)):
        return "numbers changed"
    new_tech = _tech_terms(rewrite) - _tech_terms(resume_text)
    if new_tech:
        return f"new technology terms: {sorted(new_tech)}"
    allowed = _proper_nouns(resume_text) | {"Designed", "Built", "Developed", "Implemented", "Integrated", "Engineered",
                                            "Led", "Created", "Optimized", "Improved", "Reduced", "Delivered", "Evaluated",
                                            "Analyzed", "Coordinated", "Presented", "Automated", "Enhanced", "Architected",
                                            "Partnered", "Collaborated", "Wrote", "Shipped", "Deployed", "Processed"}
    new_nouns = {w for w in _proper_nouns(rewrite) - allowed if not re.match(r"^[A-Z][a-z]+(ed|ing|s)$", w)}
    if new_nouns:
        return f"new names: {sorted(new_nouns)}"
    from .quality import buzzwords
    added = set(buzzwords(rewrite)) - set(buzzwords(original))
    if added:
        return f"buzzwords: {sorted(added)}"
    return None


def reorder_only(p: Profile, jd: str) -> Tailored:
    jw = _keywords(jd)
    skills = sorted(p.skills, key=lambda s: -_score(s, jw) - (2 if norm_text(s) in norm_text(jd) else 0))
    exps = []
    for e in p.experience:
        bullets = sorted(e.bullets, key=lambda b: -_score(b, jw))
        exps.append({**e.model_dump(), "bullets": bullets})
    projects = sorted(p.projects, key=lambda pr: -_score(" ".join(pr.get("bullets", [])) + pr.get("tech", ""), jw))
    return Tailored(p.summary, skills, exps, projects, "reorder")


def tailor(p: Profile, company: str, title: str, jd: str, llm=None) -> Tailored:
    base = reorder_only(p, jd)
    if llm is None or not getattr(llm, "available", False):
        return base
    payload = {
        "summary": p.summary, "skills": p.skills,
        "experience": [{"index": i, "company": e.company, "title": e.title,
                        "bullets": [{"source": j, "text": b} for j, b in enumerate(e.bullets)]}
                       for i, e in enumerate(p.experience)],
        "projects": [{"index": i, "name": pr.get("name"), "bullets": pr.get("bullets", [])} for i, pr in enumerate(p.projects)],
    }
    resume_all = p.resume_text or json.dumps(payload)
    _, owned, _ = keyword_coverage(jd, resume_all)  # posting keywords the candidate's resume genuinely backs
    _, shown, _ = keyword_coverage(jd, json.dumps({"s": p.summary, "x": [e.bullets for e in p.experience]}))
    to_surface = [k for k in owned if k not in shown][:12]
    prompt = (
        f"<candidate_facts>{json.dumps(payload, ensure_ascii=False)}</candidate_facts>\n"
        f"<screener_keywords>The employer screens resumes by keyword match (ATS / AI screener). Terms from this "
        f"posting that the candidate's resume already backs, most important first: {json.dumps(owned)}. "
        f"Of these, not yet in the summary or bullets: {json.dumps(to_surface)}. Use the posting's exact spelling of "
        f"each term. Work the missing ones into the summary (it may name any skill the candidate has), and into a "
        f"bullet only where that bullet's own work truly involved it.</screener_keywords>\n"
        f"<job_posting>Company: {company}\nTitle: {title}\n{jd[:9000]}</job_posting>\n"
        "Lightly tailor this resume's wording for the role WITHOUT changing any facts. It is printed on one page "
        "that is already full, so: keep each bullet's length within about 5% of the original (same number of "
        "characters, give or take a few words); keep the bullet order and each bullet tied to its `source` index; "
        "rephrase each bullet toward what this posting asks for, in the posting's own words, wherever they "
        "truthfully describe the same work (e.g. 'low-latency', 'market data', 'trading systems', 'system design', "
        "'architecture', 'distributed systems', 'production', 'performance') - an exchange internship that designed "
        "and presented a system's architecture may fairly be called system design/architecture work; lead with the "
        "part of a bullet the posting cares most about; keep every number, metric, technology name and bolded phrase exactly; "
        "never add a technology, tool, employer, responsibility, scope or result that is not already stated. "
        "Returning a bullet unchanged is the right answer when no keyword fits. skills_order: the given skills, "
        "the ones this posting names first. summary: the original summary reworded to lead with this role's "
        "keywords the candidate has, about the same length (within 10%). projects_order: the given order."
    )
    out = llm.call(prompt, max_tokens=6000, effort="medium", schema=TAILOR_SCHEMA, task="tailor")
    if not out:
        return base
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return base
    resume_text = p.resume_text or json.dumps(payload)
    changes: list[str] = []
    # skills: only a permutation of existing skills
    known = {norm_text(s): s for s in p.skills}
    skills = [known[norm_text(s)] for s in data.get("skills_order", []) if norm_text(s) in known]
    skills = list(dict.fromkeys(skills)) + [s for s in base.skills if s not in skills]
    # summary: validated like a bullet against the original summary + resume
    summary = data.get("summary") or p.summary
    if p.summary and validate_bullet(p.summary, summary, resume_text):
        changes.append("kept original summary")
        summary = p.summary
    elif summary != p.summary:
        changes.append("rewrote summary for the role")
    if skills != list(p.skills):
        changes.append("reordered skills to lead with the posting's")
    exps = []
    by_idx = {e.get("index"): e for e in data.get("experience", []) if isinstance(e, dict)}
    for i, e in enumerate(p.experience):
        got = by_idx.get(i, {})
        bullets, used = [], set()
        for b in got.get("bullets", []):
            src = b.get("source")
            if not isinstance(src, int) or not (0 <= src < len(e.bullets)) or src in used:
                continue
            reason = validate_bullet(e.bullets[src], b.get("text", ""), resume_text)
            if reason:
                changes.append(f"kept original bullet {i}.{src} ({reason})")
                bullets.append(e.bullets[src])
            else:
                bullets.append(b["text"].strip())
                if norm_text(b["text"]) != norm_text(e.bullets[src]):
                    changes.append(f"reworded bullet {i}.{src}")
            used.add(src)
        if [e.bullets.index(b) if b in e.bullets else -1 for b in bullets] != sorted(
                e.bullets.index(b) if b in e.bullets else -1 for b in bullets):
            changes.append(f"reordered bullets at {e.company}")
        bullets += [b for j, b in enumerate(e.bullets) if j not in used]  # never drop a bullet
        exps.append({**e.model_dump(), "bullets": bullets})
    order = [i for i in data.get("projects_order", []) if isinstance(i, int) and 0 <= i < len(p.projects)]
    order = list(dict.fromkeys(order)) + [i for i in range(len(p.projects)) if i not in order]
    projects = [p.projects[i] for i in order]
    before, _, _ = keyword_coverage(jd, json.dumps({"s": p.summary, "k": p.skills, "x": [e.bullets for e in p.experience]}))
    after, _, missing = keyword_coverage(jd, json.dumps({"s": summary, "k": skills, "x": [e["bullets"] for e in exps]}))
    changes.append(f"posting keyword match {int(100 * before)}% -> {int(100 * after)}%")
    t = Tailored(summary, skills, exps, projects, "llm", changes)
    t.coverage = {"before": round(before, 2), "after": round(after, 2), "missing_not_in_resume": missing[:15]}
    return t


def _month(s: str) -> str:
    m = re.match(r"(\d{4})-(\d{2})", s or "")
    if not m:
        return s or ""
    names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    return f"{names[int(m.group(2)) - 1]} {m.group(1)}"


def render_pdf(p: Profile, t: Tailored, path: Path) -> Path:
    d = Doc(margin=48, top=752)
    d.line(p.full_name, size=17, bold=True, align="center", gap=1.0)
    contact = " | ".join(x for x in [p.email, p.phone, f"{p.city}, {p.state}".strip(", ") if p.city else "",
                                     p.linkedin.replace("https://", "").replace("www.", ""),
                                     p.github.replace("https://", "")] if x)
    d.line(contact, size=8.8, align="center", gap=1.6)

    def heading(s: str) -> None:
        d.space(5)
        d.line(s.upper(), size=10.5, bold=True, gap=1.2)
        d.rule(2.5)

    if t.summary:
        heading("Summary")
        d.para(t.summary, size=9.5)
    if t.skills:
        heading("Technical Skills")
        d.para(", ".join(t.skills), size=9.5)
    if t.experience:
        heading("Experience")
        for e in t.experience:
            d.space(2)
            d.line(f"{e['title']} - {e['company']}", size=9.8, bold=True,
                   right=f"{_month(e.get('start'))} - {_month(e.get('end')) or 'Present'}")
            if e.get("location"):
                d.line(e["location"], size=8.8, gap=1.15)
            for b in e["bullets"]:
                d.para(b, size=9.3, indent=6, bullet="-")
    if t.projects:
        heading("Projects")
        for pr in t.projects:
            d.space(2)
            d.line(f"{pr.get('name', '')}" + (f" | {pr['tech']}" if pr.get("tech") else ""), size=9.8, bold=True,
                   right=_month(pr.get("date", "")))
            for b in pr.get("bullets", []):
                d.para(b, size=9.3, indent=6, bullet="-")
    if p.education:
        heading("Education")
        for e in p.education:
            d.line(f"{e.degree} in {e.field}" if e.field else e.degree, size=9.8, bold=True,
                   right=f"{_month(e.start)} - {_month(e.graduation)}".strip(" -"))
            d.line(e.school + (f" | GPA: {e.gpa}" if e.gpa else ""), size=9.3, gap=1.25)
    return d.save(path)


def original_pdf(p: Profile) -> Optional[Path]:
    r = p.default_resume()
    if not r:
        return None
    path = data_dir() / "resumes" / r.filename
    return path if path.exists() and path.suffix.lower() == ".pdf" else None


def tailored_resume(p: Profile, app_id: str, company: str, title: str, jd: str, llm=None
                    ) -> tuple[Optional[Path], Tailored]:
    """The candidate's own resume PDF with reworded lines edited in place (layout, sections, coursework and
    spacing untouched). Returns (None, t) when nothing worth changing fits: then the original is sent as is."""
    t = tailor(p, company, title, jd, llm)
    src = original_pdf(p)
    if t.method != "llm" or src is None:
        return None, t
    from .layout import apply, parse, plan
    layout = parse(src)
    if layout is None:
        t.changes.append("original PDF layout not editable: sent unchanged")
        return None, t
    edits, notes = [], []
    if p.summary and t.summary and norm_text(t.summary) != norm_text(p.summary):
        e = plan(layout, t.summary, p.summary)
        (edits.append(e), notes.append("reworded summary")) if e else notes.append("kept summary (rewrite didn't fit its lines)")
    for i, e in enumerate(p.experience):
        new_by_orig = {}
        for b in t.experience[i]["bullets"] if i < len(t.experience) else []:
            for orig in e.bullets:
                if b != orig and orig not in new_by_orig and difflib.SequenceMatcher(None, orig, b).ratio() > 0.5:
                    new_by_orig[orig] = b
                    break
        for orig, new in new_by_orig.items():
            ed = plan(layout, new, orig)
            if ed:
                edits.append(ed)
                notes.append(f"reworded a {e.company} bullet")
            else:
                notes.append(f"kept a {e.company} bullet (rewrite didn't fit its lines)")
    if t.coverage:
        notes.append(f"posting keyword match {int(100 * t.coverage['before'])}% -> {int(100 * t.coverage['after'])}%")
    t.changes = notes
    if not edits:
        t.method = "original"
        return None, t
    safe = re.sub(r"[^A-Za-z0-9]+", "_", f"{p.last_name}_{company}_{title}")[:80].strip("_")
    path = data_dir() / "resumes" / "tailored" / f"{app_id}_{safe}.pdf"
    apply(layout, edits, path)
    (path.with_suffix(".json")).write_text(json.dumps(
        {"method": "in-place", "base": src.name, "changes": t.changes, "keyword_match": t.coverage,
         "edits": [{"before": ed.block.text, "after": ed.text} for ed in edits]}, indent=1), encoding="utf-8")
    t.method = "in-place"
    return path, t
