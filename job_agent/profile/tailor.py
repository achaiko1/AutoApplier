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


def _keywords(text: str) -> set[str]:
    return set(norm_text(text).split())


def _score(text: str, jd_words: set[str]) -> float:
    w = _keywords(text)
    return len(w & jd_words) / (len(w) ** 0.5 + 1)


NUM = re.compile(r"\d+(?:\.\d+)?")


def _tech_terms(text: str) -> set[str]:
    found = set()
    for s in SKILL_VOCAB + ["TCP", "UDP", "multicast", "BBO", "TOM", "LangGraph", "Streamlit", "Pydantic", "JIRA",
                            "GitHub Actions", "AST", "PDF", "SEO", "API", "APIs", "CI", "Q&A"]:
        if re.search(r"(?<![A-Za-z])" + re.escape(s) + r"(?![A-Za-z])", text, re.I):
            found.add(s.lower())
    return found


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
    prompt = (
        f"<candidate_facts>{json.dumps(payload, ensure_ascii=False)}</candidate_facts>\n"
        f"<job_posting>Company: {company}\nTitle: {title}\n{jd[:9000]}</job_posting>\n"
        "Tailor this resume for the role WITHOUT changing any facts. Rules: keep every bullet (same count per job, "
        "each tied to its `source` index); you may reorder bullets and reword them to emphasise what the posting "
        "values, using the posting's vocabulary only where it truthfully describes the same work; keep every number "
        "and metric exactly; never add a technology, tool, employer, responsibility, scope or result that is not "
        "already stated; skills_order must be a reordering of the given skills only (no additions); rewrite the "
        "summary in at most 2 sentences using only stated facts; projects_order is a reordering of project indexes."
    )
    out = llm.call(prompt, max_tokens=6000, effort="medium", schema=TAILOR_SCHEMA)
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
    return Tailored(summary, skills, exps, projects, "llm", changes)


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


def tailored_resume(p: Profile, app_id: str, company: str, title: str, jd: str, llm=None) -> tuple[Path, Tailored]:
    t = tailor(p, company, title, jd, llm)
    safe = re.sub(r"[^A-Za-z0-9]+", "_", f"{p.last_name}_{company}_{title}")[:80].strip("_")
    path = data_dir() / "resumes" / "tailored" / f"{app_id}_{safe}.pdf"
    render_pdf(p, t, path)
    (path.with_suffix(".json")).write_text(json.dumps(
        {"method": t.method, "changes": t.changes, "summary": t.summary, "skills": t.skills,
         "experience": t.experience, "projects": t.projects}, indent=1), encoding="utf-8")
    return path, t
