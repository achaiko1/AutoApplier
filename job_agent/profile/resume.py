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
        found = find_skills(text)
        p.skills = list(dict.fromkeys((p.skills or []) + [x for x in found if x not in (p.skills or [])]))
        p.pending_resume_additions = ""  # now on the resume itself
    store.save_profile(p)
    return rv
