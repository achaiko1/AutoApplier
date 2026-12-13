"""Resume upload and fact extraction.

Extraction only fills EMPTY profile fields with values found verbatim in the
resume (email, phone, links, skills from a known vocabulary). Education and
experience are shown for confirmation in the dashboard; nothing is invented.
"""
from __future__ import annotations

import re
import shutil
import uuid
from datetime import datetime
from pathlib import Path

from ..models import norm_text
from ..config import ConfigStore, ResumeVersion, data_dir

SKILL_VOCAB = ["Python", "Java", "C++", "C", "C#", "Go", "Rust", "JavaScript", "TypeScript", "SQL", "Bash", "R", "Scala",
               "Kotlin", "Swift", "React", "Node.js", "Next.js", "Django", "Flask", "FastAPI", "Spring", "PostgreSQL",
               "MySQL", "MongoDB", "Redis", "Kafka", "Docker", "Kubernetes", "AWS", "GCP", "Azure", "Terraform", "Linux",
               "Git", "PyTorch", "TensorFlow", "scikit-learn", "pandas", "NumPy", "LangChain", "LLM", "RAG", "OpenAI",
               "Claude", "Machine Learning", "Deep Learning", "NLP", "Computer Vision", "Spark", "Airflow", "GraphQL",
               "REST", "gRPC", "CI/CD", "HTML", "CSS", "Tailwind", "Vue", "Angular", "Jenkins", "Selenium", "Playwright",
               "Pytest", "JUnit", "Multithreading", "Distributed Systems", "Data Structures", "Algorithms", "MATLAB",
               "Excel", "Tableau", "Power BI", "Snowflake", "Databricks", "dbt", "Hadoop", "Elasticsearch", "FIX",
               "Low Latency", "Networking", "TCP/IP", "Embedded", "CUDA", "OpenCV", "Hugging Face", "Vector Databases"]


def extract_links(path: Path) -> list[str]:
    """URLs behind hyperlinks in a PDF resume (e.g. a "Live demo" link whose URL isn't printed)."""
    out: list[str] = []
    if path.suffix.lower() != ".pdf":
        return out
    try:
        from pypdf import PdfReader
        for page in PdfReader(str(path)).pages:
            for a in page.get("/Annots") or []:
                obj = a.get_object()
                uri = (obj.get("/A") or {}).get("/URI")
                if uri and str(uri) not in out:
                    out.append(str(uri))
    except Exception:
        pass
    return out


def extract_text(path: Path) -> str:
    if path.suffix.lower() == ".pdf":
        from pypdf import PdfReader
        t = "\n".join((p.extract_text() or "") for p in PdfReader(str(path)).pages)
        lines = [l for l in t.splitlines() if l.strip()]
        if lines and sum(len(l) for l in lines) / len(lines) < 15:  # one word per line: re-join
            t = re.sub(r"\s*\n\s*", " ", t)
            t = re.sub(r"\s+([.,;:])", r"\1", t)
            t = re.sub(r" (?=- [A-Z])", "\n", t)
        return re.sub(r"[ \t]+", " ", t).strip()
    if path.suffix.lower() in (".txt", ".md"):
        return path.read_text(encoding="utf-8", errors="replace")
    if path.suffix.lower() == ".docx":
        import zipfile
        xml = zipfile.ZipFile(path).read("word/document.xml").decode("utf-8", "replace")
        return re.sub(r"<[^>]+>", " ", xml.replace("</w:p>", "\n"))
    return ""


def find_skills(text: str) -> list[str]:
    found = []
    for s in SKILL_VOCAB:
        rx = r"(?<![A-Za-z])" + re.escape(s) + r"(?![A-Za-z+#])"
        if s in ("C", "R", "Go"):
            rx = r"(?<![A-Za-z/])" + re.escape(s) + r"(?=[,;/|)\s])"
        if re.search(rx, text, 0 if len(s) <= 3 else re.I):
            found.append(s)
    return found


_MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
_HEAD = re.compile(r"^\s*(summary|profile|(tools ?/ ?)?(technical )?skills.*|(work |professional )?experience|projects?|"
                   r"education|certifications?|awards?|leadership|activities)\s*$", re.I)
_ROLE = re.compile(r"^(?P<title>.+?)\s+[-\u2013\u2014]\s+(?P<company>[^|]+?)\s*\|\s*(?P<loc>[^|]+?)\s*\|\s*"
                   r"(?P<start>[A-Za-z]{3,9}\.? \d{4})\s*[-\u2013\u2014]\s*(?P<end>[A-Za-z]{3,9}\.? \d{4}|present|current)\s*$", re.I)


def _ym(s: str) -> str:
    m = re.match(r"([A-Za-z]{3})[a-z]*\.? (\d{4})", s.strip())
    if not m or m.group(1).lower() not in _MONTHS:
        return s.strip()
    return f"{m.group(2)}-{_MONTHS[m.group(1).lower()]:02d}"


def _bullets(lines: list[str]) -> list[str]:
    out: list[str] = []
    for l in lines:
        t = l.strip()
        if not t:
            continue
        if re.match(r"^[-\u2022\u25aa*]\s+", t):
            out.append(re.sub(r"^[-\u2022\u25aa*]\s+", "", t))
        elif out:
            out[-1] = (out[-1] + " " + t).strip()
    return [re.sub(r"\s+", " ", b).strip() for b in out if b.strip()]


def parse_sections(text: str) -> dict:
    """Summary, work experience and projects from resume text laid out the usual way:
    'Title - Company | Location | Mon YYYY - Mon YYYY' followed by '- bullet' lines. Only what is printed is read."""
    sections: dict[str, list[str]] = {}
    cur = None
    for line in (text or "").splitlines():
        h = _HEAD.match(line)
        if h:
            w = h.group(1).lower()
            cur = ("summary" if w in ("summary", "profile") else "experience" if "experience" in w else
                   "projects" if w.startswith("project") else "skills" if "skill" in w else w)
            sections.setdefault(cur, [])
            continue
        if cur:
            sections[cur].append(line)
    out: dict = {}
    if sections.get("summary"):
        out["summary"] = re.sub(r"\s+", " ", " ".join(sections["summary"])).strip()
    exp, block = [], None
    for line in sections.get("experience", []):
        m = _ROLE.match(line.strip())
        if m:
            block = {"title": m["title"].strip(), "company": m["company"].strip(), "location": m["loc"].strip(),
                     "start": _ym(m["start"]), "end": "present" if m["end"].lower() in ("present", "current") else _ym(m["end"]),
                     "lines": []}
            exp.append(block)
        elif block is not None:
            block["lines"].append(line)
    out["experience"] = [{**{k: v for k, v in b.items() if k != "lines"}, "bullets": _bullets(b["lines"])} for b in exp]
    projects, pb = [], None
    for line in sections.get("projects", []):
        t = line.strip()
        if t and not re.match(r"^[-\u2022\u25aa*]\s+", t) and "|" in t and (pb is None or pb["lines"]):
            name = re.split(r"\s*[:|]\s*", t, 1)[0].strip()
            pb = {"name": name, "header": t, "lines": []}
            projects.append(pb)
        elif pb is not None:
            pb["lines"].append(line)
    out["projects"] = [{"name": b["name"], "description": b["header"], "bullets": _bullets(b["lines"])} for b in projects]
    return out


def apply_sections(p, text: str) -> bool:
    """Read the resume's own summary, roles and projects into the profile, so tailoring edits the lines the
    resume really has. Returns True when something was read."""
    try:
        parsed = parse_sections(text)
    except Exception:
        return False
    if parsed.get("experience"):
        from ..config import Experience
        p.experience = [Experience(**e) for e in parsed["experience"]]
    if parsed.get("summary"):
        p.summary = parsed["summary"]
    if parsed.get("projects"):
        links = {norm_text(pr.get("name", "")): pr.get("link") for pr in p.projects if pr.get("link")}
        p.projects = [{**pr, **({"link": links[norm_text(pr["name"])]} if norm_text(pr["name"]) in links else {})}
                      for pr in parsed["projects"]]
    return bool(parsed.get("experience") or parsed.get("summary"))


def add_resume(store: ConfigStore, src: Path, label: str = "default", make_default: bool = True) -> ResumeVersion:
    rid = datetime.now().strftime("%Y%m%d") + "-" + uuid.uuid4().hex[:6]
    dest = data_dir() / "resumes" / f"{rid}{src.suffix.lower()}"
    shutil.copy(src, dest)
    text = extract_text(dest)
    p = store.profile()
    if make_default:
        for r in p.resumes:
            r.default = False
    rv = ResumeVersion(id=rid, filename=dest.name, label=label, uploaded_at=datetime.now().isoformat(timespec="seconds"),
                       default=make_default)
    p.resumes.append(rv)
    if make_default:
        p.resume_text = text[:30000]
        m = re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", text)
        if m and not p.email:
            p.email = m.group(0)
        m = re.search(r"(\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}", text)
        if m and not p.phone:
            p.phone = m.group(0).strip()
        m = re.search(r"(https?://)?(www\.)?linkedin\.com/in/[\w-]+/?", text, re.I)
        if m and not p.linkedin:
            p.linkedin = m.group(0) if m.group(0).startswith("http") else "https://" + m.group(0)
        m = re.search(r"(https?://)?(www\.)?github\.com/[\w-]+/?", text, re.I)
        if m and not p.github:
            p.github = m.group(0) if m.group(0).startswith("http") else "https://" + m.group(0)
        apply_sections(p, text)
        found = find_skills(text)
        p.skills = list(dict.fromkeys((p.skills or []) + [x for x in found if x not in (p.skills or [])]))
        p.pending_resume_additions = ""  # now on the resume itself
    store.save_profile(p)
    return rv
