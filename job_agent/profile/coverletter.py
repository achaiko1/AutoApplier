"""Grounded cover letter without any AI.

Every sentence is built from the candidate's own profile: the resume bullets that best
match the posting (first sentence, verbatim apart from the leading capital), skills that
appear in both the profile and the posting, and education facts. No generic praise of
the company and nothing that isn't on the resume.
"""
from __future__ import annotations

import re

from ..config import Profile
from ..models import norm_text
from .answers import JobContext


def _kw(text: str) -> set[str]:
    return set(norm_text(text).split())


def _first_sentence(b: str) -> str:
    s = re.split(r"(?<=[.!?])\s+(?=[A-Z])", b.strip())[0].rstrip(".")
    return s[:1].lower() + s[1:] if s[:2] != s[:2].upper() else s


def _month_year(iso: str) -> str:
    import calendar
    m = re.match(r"(\d{4})-(\d{2})", iso or "")
    return f"{calendar.month_name[int(m.group(2))]} {m.group(1)}" if m else iso


def _skill_in(skill: str, jd_norm: str, jd_raw: str) -> bool:
    if re.search(r"[^\w\s]", skill):  # C++, TCP/IP, C#: match literally
        return re.search(r"(?<![\w+#])" + re.escape(skill) + r"(?![\w+#])", jd_raw, re.I) is not None
    return re.search(r"\b" + re.escape(norm_text(skill)) + r"\b", jd_norm) is not None


def template_cover_letter(ctx: JobContext, p: Profile) -> str:
    jd = f"{ctx.title}\n{ctx.description}"
    jw, jn = _kw(jd), norm_text(jd)
    paras = [f"Dear Hiring Team,"]

    intro = f"I'm applying for the {ctx.title} role at {ctx.company}."
    if p.education:
        e = p.education[0]
        when = _month_year(e.graduation)
        verb = "graduated" if when and re.match(r"\d{4}-\d{2}", e.graduation or "") and e.graduation <= _now_ym() else "graduate"
        hon = f" ({e.honors.lower()})" if getattr(e, "honors", "") else ""
        field = f" in {e.field}" if e.field else ""
        intro += (f" I {'' if verb == 'graduated' else 'will '}{verb} from {e.school} in {when} with a "
                  f"{e.degree}{field}{hon}.")
    paras.append(intro)

    # Best-matching bullet per experience, most relevant experiences first.
    picks = []
    for e in p.experience:
        if not e.bullets:
            continue
        best = max(e.bullets, key=lambda b: len(_kw(b) & jw))
        picks.append((len(_kw(best) & jw), e, best))
    picks.sort(key=lambda t: -t[0])
    exp_sents = []
    for _, e, b in picks[:2]:
        role = re.sub(r"\s*\(.*?\)", "", e.title).strip()
        exp_sents.append(f"As a {role} at {e.company}, I {_first_sentence(b)}.")
    if exp_sents:
        paras.append(" ".join(exp_sents))

    matched = [s for s in p.skills if _skill_in(s, jn, jd)]
    if matched:
        lst = matched[:5]
        joined = lst[0] if len(lst) == 1 else ", ".join(lst[:-1]) + " and " + lst[-1]
        paras.append((f"The posting asks for {joined}, all of which I have worked with." if len(lst) > 1 else f"The posting asks for {joined}, which I have worked with."))

    loc = ""
    if p.city and ctx.geo_priority in (1, 2, 3):
        loc = f" I live in {p.city}, {p.state} and can commute to the office."
    elif ctx.geo_priority == 4:
        loc = " I'm set up to work remotely."
    paras.append(f"I can start {('immediately' if (p.earliest_start_date or '').lower() in ('', 'immediately', 'asap') else 'on ' + p.earliest_start_date)}.{loc} "
                 f"I'd welcome the chance to talk about the role.")
    paras.append(f"Sincerely,\n{p.full_name}")
    return "\n\n".join(paras)


def _now_ym() -> str:
    from datetime import date
    return date.today().strftime("%Y-%m")
