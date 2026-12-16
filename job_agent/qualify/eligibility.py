"""Hard eligibility gates and seniority evaluation from title + description."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from ..config import Profile, SenioritySettings
from .titles import TitleMatch

_NUM = r"(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)"
_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
YEARS = re.compile(_NUM + r"\s*(?:\+|plus)?\s*(?:(?:-|–|to)\s*" + _NUM + r"\s*\+?\s*)?(?:years?|yrs?)", re.I)
EXPERIENCE_CTX = re.compile(r"experience|professional|industry|work(ing)?|engineering|developing|building|coding|"
                            r"programming|software|background", re.I)
PREFERRED_CTX = re.compile(r"prefer|nice to have|bonus|plus\b|ideal|desired|a plus", re.I)
NOT_EXP_CTX = re.compile(r"years? (old|of age)|founded|in business|history|anniversary|since|over the (past|last)|"
                         r"for (the )?(next|past)|vesting|warranty|we('| a)re|company|our team has|"
                         r"\bage\b|retention|commitment", re.I)

CLEARANCE = re.compile(r"(active|current|must (have|possess|hold)|required?)[^.\n]{0,60}"
                       r"(ts/sci|top secret|secret|security|dod|public trust) clearance|"
                       r"(ts/sci|top secret|secret) clearance[^.\n]{0,40}(required|must)", re.I)
# needs a clearance the candidate already holds (not just the ability to obtain one)
ACTIVE_CLEARANCE = re.compile(r"\b(active|current|existing|in-scope)\b[^.\n]{0,30}(ts/sci|top secret|secret|security|dod|public trust)?"
                              r" ?clearance|must (currently )?(have|possess|hold) (an? )?(active |current )?"
                              r"(ts/sci|top secret|secret|security|dod|public trust) clearance|"
                              r"clearance[^.\n]{0,30}(required|is a must) (at|on|prior to|before) (time of )?(hire|start|day one)", re.I)
STUDENT_ONLY = re.compile(r"(must be|currently) (currently )?enrolled|returning to (school|university)|"
                          r"pursuing a (bachelor|master|degree)[^.\n]{0,40}(graduat\w+ (in|by) 202[89])|"
                          r"rising (junior|senior)", re.I)
PHD_REQUIRED = re.compile(r"ph\.?d\.?[^.\n]{0,40}(required|is a must)|(require|must have)[^.\n]{0,30}ph\.?d", re.I)
UNPAID = re.compile(r"\bunpaid\b|\bvolunteer\b|equity[- ]only|no salary", re.I)
# phrases that mark a posting as mid/senior level even when the title doesn't say so
SENIOR_SIGNALS = re.compile(r"mentor(ing|ship)? (of )?(junior|other|less experienced|newer) (engineers|developers|team)|"
                            r"technical leadership|tech lead|lead (a team|teams|the design|technical|engineering)|"
                            r"proven track record|seasoned|extensive (professional |industry )?experience|deep expertise|"
                            r"senior[- ]level|mid[- ]level|mid[- ]senior|experienced (software |backend |full[- ]stack )?"
                            r"(engineer|developer)s?\b|subject matter expert|architect(ing|ed)? (large|complex|distributed)|"
                            r"set (the )?technical direction|drive technical strategy", re.I)
ENTRY_SIGNALS = re.compile(r"new grad|recent graduate|entry[- ]level|early[- ]career|junior (role|position|engineer role|developer role)|0\s*[-–]\s*[123]\s*years|"
                           r"university grad|campus|class of 202[5-8]|graduating|less than (two|2|three|3) years", re.I)
SPONSOR_REQ = re.compile(r"(only|must)[^.\n]{0,40}(h-?1b|opt|cpt|visa holders?)", re.I)


@dataclass
class Eligibility:
    eligible: bool
    reasons: list[str] = field(default_factory=list)
    min_years: Optional[int] = None
    seniority_score: float = 0.0  # 0..1
    seniority_label: str = "unspecified"


RIGHT_EXP = re.compile(r"^[^.;\n]{0,70}?\b(experience|exp\b|working (as|in|on|with)|in (software|engineering|a similar|"
                       r"industry|professional|backend|frontend|full)|of (professional|industry|hands|relevant|software|work))", re.I)
LEFT_EXP = re.compile(r"(experience|exp\.?)[^.;\n]{0,25}$", re.I)
BIO_CTX = re.compile(r"\bago\b|spent|career at|founded|veteran of|has been|have been|we.ve been|over the (past|last)", re.I)


def required_years(text: str) -> tuple[Optional[int], Optional[int]]:
    """Return (required_min_years, preferred_min_years) stated as candidate requirements."""
    req, pref = [], []
    for sent in re.split(r"(?<=[.;\n•])\s+", text or ""):
        sent = sent[:500]
        for m in YEARS.finditer(sent):
            right = sent[m.end(): m.end() + 90]
            left = sent[max(0, m.start() - 40): m.start()]
            if BIO_CTX.search(sent[max(0, m.start() - 30): m.end() + 15]):
                continue
            if not (RIGHT_EXP.search(right) or LEFT_EXP.search(left)):
                continue
            n = m.group(1).lower()
            v = _WORDS.get(n) if n in _WORDS else int(n)
            if v is None or v > 15:
                continue
            window = sent[max(0, m.start() - 120): m.end() + 120]
            (pref if PREFERRED_CTX.search(window) else req).append(v)
    return (min(req) if req else None, min(pref) if pref else None)


GRAD_CLASS_TITLE = re.compile(r"\b(20\d\d)\b[^,;|]{0,25}\b(grads?|graduates?|campus|university|new grad)\b|"
                              r"\b(campus|university hire|graduate|new grad)\b[^,;|]{0,25}\b(20\d\d)\b", re.I)
GRAD_CLASS_DESC = re.compile(r"(?<!entering )class of (20\d\d)|graduat\w+ in (the )?[^.\n]{0,25}?(20\d\d)", re.I)


def later_grad_class(title: str, description: str, profile: Profile | None) -> int | None:
    """A campus programme for a graduating class after the candidate's own (e.g. '2027 Grads' when they
    graduated in 2026). Returns that year, or None when the posting is open to the candidate's class."""
    grads = [e.graduation[:4] for e in (profile.education if profile else []) if (e.graduation or "")[:4].isdigit()]
    if not grads:
        return None
    mine = max(int(g) for g in grads)
    years = set()
    for m in GRAD_CLASS_TITLE.finditer(title or ""):
        years.add(int(m.group(1) or m.group(4)))
    for m in GRAD_CLASS_DESC.finditer(description or ""):
        years.add(int(m.group(1) or m.group(3)))
    if not years or any(y <= mine for y in years):
        return None
    if re.search(r"recent(ly)? grad|graduated (with|in)|have graduated|already graduated", description or "", re.I):
        return None
    return min(years)


def evaluate(title: str, tm: TitleMatch, description: str, employment_type: str | None,
             cfg: SenioritySettings, profile: Profile | None = None) -> Eligibility:
    reasons: list[str] = []
    d = description or ""
    if tm.excluded_by:
        reasons.append(f"title excluded ({tm.excluded_by})")
    if tm.family is None and not tm.excluded_by:
        reasons.append("title not a target role")
    if tm.level_hint == "intern":
        grad_ok = re.search(r"(recent|new) grad|graduat(ed|es)|post-?grad", d, re.I)
        if not cfg.include_internships or not grad_ok:
            reasons.append("internship")
    if tm.level_hint == "level2" and not cfg.allow_level_ii:
        reasons.append("level II")
    if cfg.exclude_clearance_required and CLEARANCE.search(d):
        eligible = bool(profile and ((profile.disclosures.get("clearance_eligible") or {}).get("confirmed")
                                     and (profile.disclosures.get("clearance_eligible") or {}).get("answer") is True))
        if not (profile and profile.security_clearance) and (not eligible or ACTIVE_CLEARANCE.search(d)):
            reasons.append("security clearance required")
    if STUDENT_ONLY.search(d):
        reasons.append("student-only")
    later = later_grad_class(title, d, profile)
    if later:
        reasons.append(f"only for the class of {later}")
    if PHD_REQUIRED.search(d):
        reasons.append("PhD required")
    if UNPAID.search(d[:3000]) and re.search(r"\bunpaid\b", d, re.I):
        reasons.append("unpaid")
    et = (employment_type or "").lower()
    if not cfg.include_contract and ("contract" in et or "temporary" in et):
        reasons.append("contract")
    if "part" in et and "time" in et:
        reasons.append("part-time")

    req, pref = required_years(d)
    if req is not None and req > cfg.max_required_years:
        reasons.append(f"requires {req}+ years")

    if re.search(r"\b(intermediate|mid[- ]?level|mid[- ]senior|experienced)\b", title or "", re.I):
        reasons.append("title is mid-level")
    entry_txt = bool(ENTRY_SIGNALS.search(d))
    senior_hits = {m.group(0).lower() for m in SENIOR_SIGNALS.finditer(d)}
    if tm.level_hint != "entry" and not entry_txt and len(senior_hits) >= 2:
        reasons.append("posting reads mid/senior level (" + ", ".join(sorted(senior_hits)[:3]) + ")")
    if tm.level_hint == "level2" and not entry_txt and req is not None and req > cfg.max_required_years:
        # D's range is 0-3 years (2026-12-16): a Level II role asking for up to that, or naming no number, is in
        # range; the AI fit score still has to clear the bar before anything is sent
        reasons.append("level II without an entry-level signal")

    # seniority score
    label = tm.level_hint
    if tm.level_hint == "entry":
        score = 1.0
    elif tm.level_hint == "level2":
        score = 0.55
    else:
        score = 0.75
    eff = req if req is not None else pref
    if eff is not None:
        if eff <= 1:
            score = max(score, 0.95)
        elif eff < cfg.soft_penalty_years:
            score = min(score, 0.85)
        elif eff == cfg.soft_penalty_years:
            score = min(score, 0.65)
        else:
            score = min(score, 0.4)
    if re.search(r"new grad|recent graduate|entry[- ]level|early[- ]career|0\s*[-–]\s*[12]\s*years", d, re.I):
        score = max(score, 0.9 if (req or 0) <= 2 else score)
        if label == "unspecified":
            label = "entry"
    return Eligibility(eligible=not reasons, reasons=reasons, min_years=req, seniority_score=round(score, 3),
                       seniority_label=label if label != "unspecified" else (f"{eff}+ yrs" if eff else "unspecified"))
