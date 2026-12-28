"""Answer engine: maps each application question to a truthful answer from the
confirmed profile, or marks it unresolved so the application goes to review.

Rules:
  * Every answer comes from the confirmed profile, resume facts, saved answers,
    or a grounded generator. Nothing is invented.
  * Authorization answers never leak into unrelated questions (clearance,
    export control, affiliations): each has its own explicit rule.
  * Disclosures (conflicts, non-competes, relatives...) need individual confirmation.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..config import Profile
from ..models import norm_text

log = logging.getLogger("job_agent.answers")


@dataclass
class Field:
    key: str  # unique id within the form (name / id / generated)
    label: str
    type: str  # text, textarea, email, tel, url, number, date, select, radio, checkbox, checkbox_group, file, combobox
    required: bool = False
    options: list[str] = field(default_factory=list)
    description: str = ""  # helper text near the question
    max_length: Optional[int] = None
    section: str = ""  # "employment" | "education" when the form has repeating history blocks
    retry_note: str = ""  # why the first written draft was held back (fed to the rewrite)


@dataclass
class Answer:
    value: Any  # str | bool | list[str] | Path for files | None (leave blank)
    source: str  # profile:<attr> | saved | rule:<name> | generated | default | skip
    sensitive: bool = False


@dataclass
class Unresolved:
    reason: str


@dataclass
class JobContext:
    company: str
    title: str
    location: str
    description: str = ""
    geo_priority: Optional[int] = None  # None = outside configured regions (remote etc.)
    applied_before: bool = False
    rejected: tuple = ()  # normalized labels the form refused on the last try (use the next-best answer)


YES = re.compile(r"^\s*(yes|y|true|i am|i do|i have|i will|i can|i agree|i acknowledge|i consent|authorized|agree|"
                 r"confirmed?|acknowledged?|i understand|understood|accept(ed)?|i confirm)\b", re.I)
NO = re.compile(r"^\s*(no|n|false|i am not|i do not|i don.?t|i will not|i won.?t|i cannot|not|never|i have not|"
                r"i haven.?t|i have never|none of the above)\b", re.I)
LEGALISH = re.compile(r"sponsor|visa|immigration|authori[sz]ed|citizen|clearance|convict|felon|criminal|arrest|"
                      r"disab|veteran|gender|\brace\b|ethnic|sexual|pronoun|date of birth|birth ?date|\bage\b|"
                      r"social security|\bssn\b|salary history|current (salary|compensation)|terminat|non ?compete|"
                      r"lawsuit|litigation|bankrupt|drug|background (check|screen)|\brelatives?\b|related to (anyone|someone|any|an? (current )?employee)|government|"
                      r"export|itar|signature|legal name|certify|attest|under penalty|consent")
LEGAL_AI_OK = re.compile(r"sponsor|visa|immigration|authori[sz]|citizen|nationality|export|itar|u s person|"
                         r"resident|residency|reside|country|work permit|right to work|eligib|relocat|green card|"
                         r"permanent resident|h ?1 ?b|opt\b|cpt\b|stem")
LEGAL_AI_NEVER = re.compile(r"convict|felon|criminal|arrest|disab|veteran|gender|\brace\b|ethnic|sexual|pronoun|"
                            r"birth|\bage\b|social security|\bssn\b|salary|signature|certify|attest|under penalty|"
                            r"drug|lawsuit|litigation|bankrupt|terminat|non ?compete|relatives?")
GENERIC_WORDS = {"university", "college", "of", "the", "and", "at", "in", "institute", "school", "state", "degree",
                 "s", "a", "an", "for", "campus", "main", "new"}
DECLINE = re.compile(r"decline|prefer not|do not wish|don.?t wish|not to (say|disclose|answer|self)|choose not|"
                     r"rather not|not specified|i don.?t want", re.I)

EEO_RX = re.compile(r"\b(gender|sex\b|race|racial|ethnic|hispanic|latino|veteran|military status|disability|disabled|sexual orientation|"
                    r"transgender|lgbt|pronoun)", re.I)


NEGATED = re.compile(r"\b(are|do|did|have|will|would|were|can|could) you (not|never)\b|"
                     r"\bnot (legally )?(authori[sz]ed|eligible|permitted|over)\b|\bwill not require\b|"
                     r"\bdo not (require|need)\b")


def _question_sentence(label: str) -> str:
    """The sentence that actually asks, when a statement comes first ('X is not eligible... Will you need Y?')."""
    qs = re.findall(r"[^.?!]*\?", label or "")
    return qs[-1] if qs else (label or "")


def norm_q(label: str) -> str:
    return norm_text(re.sub(r"\*|\(required\)|\(optional\)", "", label or ""))[:300]


def choose_option(options: list[str], value: Any) -> Optional[str]:
    """Pick the option that expresses `value` (bool, 'decline', or text)."""
    opts = [o for o in options if o and o.strip() and not re.match(r"^(select|choose|please select|--)", o.strip(), re.I)]
    if not opts:
        return None
    if value == "decline":
        return next((o for o in opts if DECLINE.search(o)), None)
    if isinstance(value, bool):
        rx = YES if value else NO
        hit = [o for o in opts if rx.search(o)]
        if value is False:
            # "No" must not match "Not a protected veteran"-style answers to unrelated questions
            hit = sorted(hit, key=len)
        return hit[0] if hit else None
    sval = norm_text(str(value))
    for o in opts:
        if norm_text(o) == sval:
            return o
    for o in opts:
        no = norm_text(o)
        if sval and (sval in no or (no in sval and len(no) >= 0.7 * len(sval))):
            return o
    # Fuzzy: best overlap of distinctive words ("State University - Main Campus" ->
    # "The State University of Example - Main Campus"; "Bachelor of Science" -> "Bachelor's Degree").
    want = {w for w in sval.split() if w not in GENERIC_WORDS and len(w) > 1}
    if not want:
        return None
    best, score = None, 0
    for o in opts:
        have = set(norm_text(o).split())
        sc = len(want & have)
        if sc > score or (sc == score and best is not None and sc and len(o) < len(best)):
            best, score = o, sc
    return best if score >= max(1, (len(want) + 1) // 2) else None


Rule = tuple[str, re.Pattern, Callable[[Profile, Field, JobContext], Any]]


def _bool_fact(attr: str):
    def f(p: Profile, fld: Field, ctx: JobContext):
        v = getattr(p, attr)
        return Unresolved(f"profile.{attr} not confirmed") if v is None else Answer(v, f"profile:{attr}")
    return f


def _project_links(p: Profile):
    links = [pr.get("link") for pr in p.projects if pr.get("link")]
    if links:
        return Answer(", ".join(links), "profile:projects")
    if p.github:
        return Answer(p.github, "profile:github")
    if p.website:
        return Answer(p.website, "profile:website")
    return Unresolved("no project link in profile")


def _text_fact(attr: str, sensitive: bool = False):
    def f(p: Profile, fld: Field, ctx: JobContext):
        v = getattr(p, attr)
        if v in (None, ""):
            return Unresolved(f"profile.{attr} missing")
        return Answer(v, f"profile:{attr}", sensitive)
    return f


def _disclosure(key: str):
    def f(p: Profile, fld: Field, ctx: JobContext):
        d = p.disclosures.get(key) or {}
        if not d.get("confirmed") or d.get("answer") is None:
            return Unresolved(f"disclosure '{key}' not confirmed")
        a = d["answer"]
        opts = [o for o in fld.options if o and not re.match(r"(?i)select|choose|--", o)]
        if isinstance(a, bool) and opts and not all(re.match(r"(?i)\s*(yes|no)\b", o) for o in opts):
            # options worded as statements ("I am not subject to any non-compete ..."): the negative or affirmative one
            neg = [o for o in opts if re.search(r"(?i)\b(no|not|none|never|don.t|do not|am not|n/a)\b", o)]
            pos = [o for o in opts if o not in neg and not re.search(r"(?i)prefer not|decline", o)]
            pick = (min(neg, key=len) if neg else None) if a is False else (pos[0] if len(pos) == 1 else None)
            if pick:
                return Answer(pick, f"disclosure:{key}", sensitive=True)
        return Answer(a, f"disclosure:{key}", sensitive=True)
    return f


def _previous_employee(p: Profile, fld: Field, ctx: JobContext):
    """Worked for / affiliated with this company before: yes only for an employer on the resume or the
    confirmed list; otherwise no (the candidate's standing answer, 2026-12-11)."""
    names = {norm_text(n) for n in p.previous_employers} | {norm_text(e.company) for e in p.experience if e.company}
    co = norm_text(ctx.company)
    if co and any(co == n or (len(co) > 3 and (co in n or n in co)) for n in names if n):
        return Answer(True, "profile:previous_employers")
    return Answer(False, "profile:previous_employers")


def _applied_before(p: Profile, fld: Field, ctx: JobContext):
    # the tracker's history (applications sent and interviews logged for this company)
    return Answer(bool(ctx.applied_before), "tracker:history")


def _which_office(p: Profile, fld: Field, ctx: JobContext):
    """'Which office are you applying to?': the posting's office nearest the candidate's priorities."""
    if fld.options:
        for want in (r"new york|nyc|manhattan", r"jersey|hoboken|newark", r"remote"):
            o = next((o for o in fld.options if re.search(want, o, re.I)), None)
            if o:
                return Answer(o, "rule:office_in_target_area")
        return Unresolved("no office in the target area among the options")
    loc = ctx.location or ""
    m = re.search(r"new york|nyc", loc, re.I)
    return Answer("New York" if m else (loc.split(";")[0].split("|")[0].strip() or None), "rule:office_from_posting") \
        if (m or loc) else Unresolved("office not clear")


def _start_year(p: Profile, fld: Field, ctx: JobContext):
    from datetime import date
    y = str(date.today().year)
    if p.earliest_start_date and re.match(r"\d{4}", p.earliest_start_date):
        y = max(y, p.earliest_start_date[:4])
    if fld.options:
        o = choose_option(fld.options, y)
        return Answer(o, "rule:start_year") if o else Unresolved("no start-year option")
    return Answer(y, "rule:start_year")


_NA_OPT = re.compile(r"^(n/?a|not applicable|none|does not apply|no[, ]+i am (a )?(u\.?s\.?|united states) citizen)", re.I)


def _na_option(fld: Field) -> Optional[str]:
    return next((o for o in fld.options if _NA_OPT.search(o.strip())), None)


def _citizen(p: Profile, fld: Field, ctx: JobContext):
    """Citizenship questions answered from the confirmed U.S. citizenship, including 'which country' and
    'if no, ...' follow-ups that don't apply to a U.S. citizen."""
    lab = norm_text(fld.label)
    others = [c for c in p.citizenships if norm_text(c) not in ("united states", "usa", "us", "united states of america")]
    if re.search(r"dual (citizen|national)|more than one (citizenship|nationality)|(any )?other (citizenship|"
                 r"nationalit)|citizen of (any |another )?(other )?countr", lab) and p.citizenships:
        if fld.options and not all(re.match(r"(?i)\s*(yes|no)\b", o) for o in fld.options):
            o = next((x for x in fld.options for c in others if re.search(rf"\b{re.escape(c)}\b", x, re.I)), None)
            if o:
                return Answer(o, "profile:citizenships")
        else:
            return Answer(bool(others), "profile:citizenships")
    if re.search(r"(which|what|list|all) (countr|citizenship|nationalit)", lab) and p.citizenships and not fld.options:
        return Answer(", ".join(p.citizenships), "profile:citizenships")
    asks_country = re.search(r"(which|what) (country|countries)|country (of|of your) (citizenship|nationality)|"
                             r"citizenship (country|status)|nationality|if (no|not)\b|other (country|citizenship)|"
                             r"(country|countries)\b.{0,30}citizen", lab)
    if asks_country:
        if not p.us_citizen:
            return Unresolved("citizenship country not in profile")
        if fld.options:
            o = (choose_option(fld.options, "United States") or choose_option(fld.options, "United States of America")
                 or next((x for x in fld.options if re.search(r"\bu\.?s\.?a?\b|united states|american|^citizen", x, re.I)), None)
                 or _na_option(fld))
            return Answer(o, "profile:us_citizen") if o else Unresolved("no United States option")
        if re.search(r"if (no|not)\b", lab):
            return Answer("N/A - U.S. citizen", "profile:us_citizen")
        return Answer("United States", "profile:us_citizen")
    if re.search(r"u ?s|united states|american", lab) or not re.search(r"(canad|uk|british|eu\b|european|singapore|"
                                                                     r"hong kong|australia|india|china|mexic)", lab):
        return _bool_fact("us_citizen")(p, fld, ctx)
    return Unresolved("citizenship question about another country")


def _other_country_only(p: Profile, fld: Field, ctx: JobContext):
    """'(Singapore and Hong Kong applicants only)': not applicable to a U.S. applicant."""
    if re.search(r"\b(us|u s|united states|american|new york|nyc)\b", norm_text(fld.label)):
        return Unresolved("question for U.S. applicants")
    if fld.options:
        o = _na_option(fld)
        if o:
            return Answer(o, "rule:not_applicable")
        if p.us_citizen:
            o = next((x for x in fld.options if re.search(r"citizen", x, re.I) and not re.search(
                r"\bnot\b|non", x, re.I)), None)
            if o and not fld.required:
                return Answer(None, "skip")
        return Answer(None, "skip") if not fld.required else Unresolved("other-country question without N/A option")
    return Answer("Not applicable", "rule:not_applicable")


def _salary(p: Profile, fld: Field, ctx: JobContext):
    """Pay is never a filter for this candidate: use their figure if set, else stay open (or the posting's own
    range when a number is required)."""
    lab = fld.label.lower()
    if re.search(r"current|previous|history|last", lab):
        if p.current_salary is not None and str(p.current_salary).strip() != "":
            v = str(p.current_salary).strip()
            if fld.type == "number":
                return Answer(re.sub(r"[^\d.]", "", v) or "0", "profile:current_salary")
            if fld.options:
                o = choose_option(fld.options, v) or next((x for x in fld.options if re.search(
                    r"(?i)\b(n/?a|not applicable|none|not currently employed|unemployed|student)\b|^\$?0\b", x)), None)
                return Answer(o, "profile:current_salary") if o else Unresolved("salary option not found")
            return Answer(v, "profile:current_salary")
        return Unresolved("salary history question")  # legally restricted in NY/NJ; never invented
    if p.salary_expectation and fld.type != "number":  # a number box takes the figure (below), never "Negotiable"
        v = p.salary_expectation
        if not fld.options:
            n = int(re.sub(r"\D", "", p.salary_number or "") or 0)
            if n and fld.type == "textarea" or n and re.search(r"discuss|open to|flexib", lab):
                # a sentence, not a bare word, for a written salary question
                return Answer(f"I'm targeting around ${n:,}, and I'm flexible and happy to discuss it.", "profile:salary")
            return Answer(v, "profile:salary")
        o = choose_option(fld.options, v)
        if o:
            return Answer(o, "profile:salary")
        # the saved figure is not among the options: fall through to "open" / the posting range / the number
    if fld.options:
        o = next((x for x in fld.options if re.search(r"negotiable|flexible|open|discuss|prefer not", x, re.I)), None)
        if o:
            return Answer(o, "rule:salary_open")
        rng = re.findall(r"\$\s?(\d{2,3}(?:,\d{3})+|\d{2,3}\s?[kK])", ctx.description or "")
        if rng:
            low = int(re.sub(r"\D", "", rng[0])) * (1000 if rng[0].strip().lower().endswith("k") else 1)
            o = choose_option(fld.options, f"${low:,}")
            if o:
                return Answer(o, "rule:salary_posting_range")
        if p.salary_number:
            n = int(re.sub(r"\D", "", p.salary_number) or 0)
            for o in fld.options:  # the band that contains the number ("$90,000 - $110,000", "100k-120k")
                nums = [int(x.replace(",", "")) * (1000 if k else 1)
                        for x, k in re.findall(r"(\d[\d,]*)\s*([kK])?", o) if x.replace(",", "")]
                nums = [x for x in nums if x >= 1000]
                if len(nums) >= 2 and min(nums) <= n <= max(nums):
                    return Answer(o, "profile:salary_number")
        # no band fits (another currency, a different scale): the candidate has no pay floor (D, 2026-12-19:
        # 'it doesnt matter i have no floor'), so the lowest band
        def _low(o):
            nums = [int(x.replace(",", "")) * (1000 if k else 1) for x, k in re.findall(r"(\d[\d,]*)\s*([kK])?", o)
                    if x.replace(",", "")]
            nums = [x for x in nums if x >= 1000]
            return min(nums) if nums else None
        bands = [(_low(o), i, o) for i, o in enumerate(fld.options) if _low(o) is not None]
        if bands:
            lo = min(bands)
            # "Less than 40,000 GBP" is the lowest band even though its number equals the next band's floor
            under = [o for o in fld.options if re.search(r"(?i)less than|under|below|up to|<", o)]
            return Answer(under[0] if under else lo[2], "rule:salary_no_floor")
        return Unresolved("no open or matching salary option")
    if fld.type == "number":
        rng = re.findall(r"\$\s?(\d{2,3}(?:,\d{3})+|\d{2,3}\s?[kK])", ctx.description or "")
        if rng:
            low = int(re.sub(r"\D", "", rng[0])) * (1000 if rng[0].strip().lower().endswith("k") else 1)
            return Answer(str(low), "rule:salary_posting_range")
        if p.salary_number:
            return Answer(re.sub(r"\D", "", p.salary_number), "profile:salary_number")
        return Unresolved("numeric salary and no range in the posting")
    return Answer("Flexible - open to the range budgeted for this role", "rule:salary_open")


def _high_school(p: Profile, fld: Field, ctx: JobContext):
    """High-school graduation year: the year college started (college right after high school)."""
    if not re.search(r"year|graduat|date", fld.label, re.I):
        if p.high_school and re.search(r"name|which|what|attend|school\s*\??$", fld.label, re.I):
            if fld.options:
                o = choose_option(fld.options, p.high_school)
                return Answer(o, "profile:high_school") if o else Unresolved("no matching high school option")
            return Answer(p.high_school, "profile:high_school")
        return Unresolved("high school question")
    e = p.education[0] if p.education else None
    y = (e.start or "")[:4] if e else ""
    if not y and e and re.match(r"\d{4}", e.graduation or ""):
        y = str(int(e.graduation[:4]) - 4)
    if not y:
        return Unresolved("high school year unknown")
    if fld.options:
        o = choose_option(fld.options, y)
        return Answer(o, "rule:high_school_year") if o else Unresolved("no matching year")
    return Answer(y, "rule:high_school_year")


def _region(p: Profile, fld: Field, ctx: JobContext):
    if not fld.options:
        return Answer("North America", "rule:region")
    for want in (r"north america|americas|\bnam?\b|\bamer", r"united states|\bus\b|usa", r"east"):
        o = next((o for o in fld.options if re.search(want, o, re.I)), None)
        if o:
            return Answer(o, "rule:region")
    return Unresolved("no region option fits")


def _ack_option(p: Profile, fld: Field, ctx: JobContext):
    if fld.type == "checkbox":
        return Answer(True, "rule:acknowledgement")
    if not fld.options and fld.type in ("text", "textarea"):
        return Answer("Acknowledged", "rule:acknowledgement")
    o = next((o for o in fld.options if re.search(r"acknowledg|understand|agree|^yes|i accept|confirm", o, re.I)), None)
    if not o and len(fld.options) == 1:
        o = fld.options[0]
    return Answer(o, "rule:acknowledgement") if o else Unresolved("acknowledgement without a matching option")


def _today_date(p: Profile, fld: Field, ctx: JobContext):
    """A bare date box next to a signature / acknowledgement: today's date in the format shown."""
    from datetime import date
    d = date.today()
    lab = norm_q(fld.label)
    if fld.type == "date" or lab.startswith("yyyy"):
        return Answer(d.isoformat(), "default:today")
    if lab.startswith("dd mm"):
        return Answer(d.strftime("%d/%m/%Y"), "default:today")
    return Answer(d.strftime("%m/%d/%y" if lab == "mm dd yy" else "%m/%d/%Y"), "default:today")


def _graduated(p: Profile) -> Optional[bool]:
    g = p.education[0].graduation if p.education else ""
    m = re.match(r"(\d{4})-(\d{2})", g or "")
    if not m:
        return None
    from datetime import date
    return (int(m.group(1)), int(m.group(2))) <= (date.today().year, date.today().month)


def _still_student(p: Profile, fld: Field, ctx: JobContext):
    if re.match(r"^(which|what|name|where)\b", norm_q(fld.label)):
        return _edu("school")(p, fld, ctx)  # "which university are you currently attending"
    done = _graduated(p)
    if done is None:
        return Unresolved("graduation date not in profile")
    return Answer(not done, "profile:education.graduation")


def _grad_date(p: Profile, fld: Field, ctx: JobContext):
    """Graduation in whatever shape the field wants: 'May 2026', '2026', '2026-05-15', or a matching option."""
    g = p.education[0].graduation if p.education else ""
    m = re.match(r"(\d{4})-(\d{2})", g or "")
    if not m:
        return Unresolved("graduation date not in profile")
    y, mo = m.group(1), int(m.group(2))
    lab = norm_q(fld.label)
    season = "Spring" if mo <= 6 else ("Summer" if mo <= 8 else "Fall")
    opts = [o for o in fld.options if o and not re.match(r"^(select|choose|please select|--)", o.strip(), re.I)]
    yes_no = (fld.type == "checkbox" or (opts and all(YES.search(o) or NO.search(o) for o in opts)))
    if yes_no:
        from datetime import date
        by = re.search(r"(before|by|prior to|no later than) (\w+ )?(20\d\d)", lab)
        if by:
            mon = next((i + 1 for i, n in enumerate(MONTHS) if by.group(2) and n.lower().startswith(by.group(2).strip()[:3])), 12)
            return Answer((int(y), mo) <= (int(by.group(3)), mon), "profile:education.graduation")
        done = (int(y), mo) <= (date.today().year, date.today().month)
        if re.search(r"have you graduated|did you graduate|completed (your|a) degree|already graduated", lab):
            return Answer(done, "profile:education.graduation")
        if re.search(r"recent (college )?grad|new grad", lab):
            months = (date.today().year - int(y)) * 12 + date.today().month - mo
            return Answer(-12 <= months <= 24, "profile:education.graduation")
        return Unresolved("graduation yes/no question")
    if fld.options:
        for cand in (f"{MONTHS[mo - 1]} {y}", f"{MONTHS[mo - 1][:3]} {y}", f"{season} {y}", y, f"{mo:02d}/{y}"):
            o = choose_option(fld.options, cand)
            if o:
                return Answer(o, "profile:education.graduation")
        return Unresolved("no graduation option fits")
    if re.search(r"\byear\b", lab) and "month" not in lab:
        return Answer(y, "profile:education.graduation")
    if fld.type == "date":
        return Answer(f"{y}-{mo:02d}-15", "profile:education.graduation")
    if re.search(r"mm ?/ ?yyyy|mm yyyy", fld.label.lower()):
        return Answer(f"{mo:02d}/{y}", "profile:education.graduation")
    return Answer(f"{MONTHS[mo - 1]} {y}", "profile:education.graduation")


def _relocate(p: Profile, fld: Field, ctx: JobContext):
    if p.willing_to_relocate_nyc and ctx.geo_priority in (1, 2, 4):
        return Answer(True, "profile:willing_to_relocate_nyc")
    return Unresolved("relocation outside configured area not confirmed")


def _onsite(p: Profile, fld: Field, ctx: JobContext):
    v = p.open_to_onsite if not re.search(r"hybrid", fld.label, re.I) else p.open_to_hybrid
    if v is None:
        return Unresolved("onsite/hybrid willingness not confirmed")
    if ctx.geo_priority not in (1, 2, 4):
        return Unresolved("onsite commitment outside target area")
    return Answer(v, "profile:open_to_onsite")


def _clearance_have(p: Profile, fld: Field, ctx: JobContext):
    if p.security_clearance:
        return Answer(p.security_clearance, "profile:security_clearance")
    d = p.disclosures.get("has_no_clearance") or {}
    if d.get("confirmed"):
        return Answer(False, "disclosure:has_no_clearance")
    return Unresolved("security clearance status not confirmed")


def _edu(attr: str):
    def f(p: Profile, fld: Field, ctx: JobContext):
        if not p.education:
            return Unresolved("education missing from profile")
        v = getattr(p.education[0], attr)
        if not v:
            return Unresolved(f"education.{attr} missing")
        if attr == "degree" and fld.options and not choose_option(fld.options, v):
            # "Bachelor of Science" vs a level list ("Bachelors Degree", "Bachelor's", "BS/BA")
            for lvl, rx in ((r"bachelor|\bb\.?s\b|\bb\.?a\b|undergrad", r"bachelor|\bb\.?s\.?\b|\bb\.?a\.?\b|undergrad|4.year"),
                            (r"master|\bm\.?s\b|\bmba\b", r"master|\bm\.?s\.?\b|\bmba\b|graduate degree"),
                            (r"ph\.?d|doctor", r"ph\.?d|doctor")):
                if re.search(lvl, v, re.I):
                    o = next((o for o in fld.options if re.search(rx, o, re.I)), None)
                    if o:
                        return Answer(o, "profile:education.degree")
        if attr == "graduation" and re.search(r"\byear\b", fld.label, re.I):
            v = v[:4]
        return Answer(v, f"profile:education.{attr}")
    return f


RACE_RX = re.compile(r"\brace\b|racial|ethnic", re.I)


def _eeo(p: Profile, fld: Field, ctx: JobContext):
    lab = fld.label.lower()
    if fld.options and len(fld.options) <= 2 and all(re.search(r"consent|acknowledg|agree|understand|confirm", o, re.I)
                                                       for o in fld.options):
        # an equal-opportunity statement to accept ("Pre-employment Statement ... [I Consent]"), not an EEO question
        return Answer(fld.options[0], "rule:eeo_statement_ack")
    if p.eeo_policy == "answers" and RACE_RX.search(lab) and not re.search(r"hispanic|latin", lab):
        multi = p.eeo_answers.get("race_multi") or []
        single = p.eeo_answers.get("race")
        if fld.type == "checkbox_group" and multi and fld.options:
            picks = [o for o in fld.options if any(re.search(m, o, re.I) for m in multi)]
            if picks:
                return Answer(picks, "profile:eeo_answers", sensitive=True)
        if single and fld.options:
            refused = norm_q(fld.label) in ctx.rejected  # the form refused the first choice last time
            opt = None if refused else (choose_option(fld.options, single) or next(
                (o for o in fld.options if re.search(r"two or more|multi", o, re.I)), None))
            fb = p.eeo_answers.get("race_fallback")
            for cand in ([fb] if isinstance(fb, str) else list(fb or [])):
                if opt:
                    break
                opt = next((o for o in fld.options if norm_text(o) == norm_text(cand)), None) or next(
                    (o for o in fld.options if re.search(rf"\b{re.escape(cand)}\b", o, re.I)), None)
            if opt:
                return Answer(opt, "profile:eeo_answers", sensitive=True)
    if p.eeo_policy == "answers" and not fld.options and re.search(r"\brace\b|ethnic", lab):
        fb = p.eeo_answers.get("race_fallback")
        first = fb if isinstance(fb, str) else (list(fb or []) or [None])[0]
        if first:
            return Answer(first, "profile:eeo_answers", sensitive=True)  # a type-to-search list with no options read
    if p.eeo_policy == "answers":
        for k, v in p.eeo_answers.items():
            if k in ("race", "race_multi", "ethnicity"):
                continue
            if k in ("race_fallback",) or not isinstance(v, str):
                continue
            if k.lower() == "disability" and re.search(r"accommodat|veteran", lab):
                continue  # "do you need an accommodation" is a different question
            if k.lower() == "gender" and re.search(r"transgender|identity differ|sex assigned", lab):
                continue  # a different question from gender itself: declined unless answered separately
            if k.lower() in lab:
                if fld.options and not choose_option(fld.options, v):
                    syn = {"male": r"^\s*(man|men|male)\b", "female": r"^\s*(woman|women|female)\b"}.get(norm_text(v))
                    o = next((o for o in fld.options if syn and re.search(syn, o, re.I)), None)
                    if o:
                        return Answer(o, "profile:eeo_answers", sensitive=True)  # "Male" -> "Man"
                return Answer(v, "profile:eeo_answers", sensitive=True)
    if re.search(r"pronoun", lab):
        if not fld.required:
            return Answer(None, "skip")  # the candidate prefers to leave pronouns blank unless required
        if p.pronouns:
            if fld.options:
                want = norm_text(p.pronouns).replace(" ", "")
                o = next((x for x in fld.options if norm_text(x).replace(" ", "").startswith(want[:5])), None)
                if o:
                    return Answer(o, "profile:pronouns", sensitive=True)
            else:
                return Answer(p.pronouns, "profile:pronouns", sensitive=True)
    if fld.options:
        opt = choose_option(fld.options, "decline")
        if opt:
            return Answer(opt, "rule:eeo_decline", sensitive=True)
    if not fld.required:
        return Answer(None, "skip")
    return Unresolved("EEO question without a decline option")


def _employed_now(p: Profile) -> bool:
    end = (p.experience[0].end or "").strip().lower() if p.experience else "x"
    return end in ("", "present", "current", "now")


def _current_job(p: Profile, fld: Field, what: str):
    """Current company / title. Someone not employed right now gets the most recent job when the label
    also allows it ("current or most recent"), nothing when the field is optional, and
    "Not currently employed" when it is required (the candidate's own wording, 2026-12-11)."""
    if not p.experience or not getattr(p.experience[0], what):
        return Answer(None, "skip") if not fld.required else Unresolved(f"no {what} in profile")
    val = getattr(p.experience[0], what)
    lab = norm_q(fld.label)
    if _employed_now(p) or re.search(r"most recent|previous|last|prior|former", lab):
        return Answer(val, "profile:experience")
    if not fld.required:
        return Answer(None, "skip")
    if fld.options:
        o = next((o for o in fld.options if re.search(r"not (currently )?employed|unemployed|none|n/?a\b", o, re.I)), None)
        return Answer(o, "rule:not_employed") if o else Answer(val, "profile:experience")
    return Answer("Not currently employed", "rule:not_employed")


def _min_years(p: Profile, fld: Field, ctx: JobContext):
    """'Do you have at least N years of experience?' answered truthfully from confirmed full-time years."""
    m = re.search(r"(\d{1,2})\s*\+?\s*(?:or more )?(years|yrs)", fld.label, re.I)
    if not m or p.professional_experience_years is None:
        return Unresolved("experience-years question")
    return Answer(p.professional_experience_years >= int(m.group(1)), "profile:professional_experience_years")


def _local_to(p: Profile, fld: Field, ctx: JobContext):
    # NYC metro residents (NY/NJ/CT) are local for NYC questions; anything else needs review.
    if (p.state or "").upper() in ("NY", "NJ", "CT"):
        if fld.options and any(re.search(r"^(i am |i.m )?local to", o, re.I) for o in fld.options):
            o = next((o for o in fld.options if re.search(r"^(i am |i.m )?local to .{0,20}(nyc|new york)", o, re.I)), None)
            return Answer(o, "profile:state_in_nyc_metro") if o else Unresolved("no 'local to NYC' option")
        return Answer(True, "profile:state_in_nyc_metro")
    return Unresolved("not clearly local")


def _seniority_level(p: Profile, fld: Field, ctx: JobContext):
    if not fld.options or p.professional_experience_years is None or p.professional_experience_years > 2:
        return Unresolved("seniority level")
    for want in (r"new grad|entry|junior|graduate", r"trainee|intern|associate"):
        o = next((o for o in fld.options if re.search(want, o, re.I)), None)
        if o:
            return Answer(o, "rule:seniority_level")
    return Unresolved("no entry-level option")


def _consent(p: Profile, fld: Field, ctx: JobContext):
    # Standard acknowledgements of the employer's privacy notice / data processing for the application.
    return Answer(True, "rule:privacy_ack")


MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]


def _history_date(p: Profile, fld: Field, ctx: JobContext):
    """Start/end month/year inside a repeating employment or education block (most recent entry)."""
    lab = norm_q(fld.label)
    if fld.section == "employment" and p.experience:
        e = p.experience[0]
        iso = e.start if re.match(r"^(start|from)", lab) or "started" in lab else e.end
    elif fld.section == "education" and p.education:
        e = p.education[0]
        iso = e.start if re.match(r"^(start|from)", lab) or "started" in lab else e.graduation
    elif "graduat" in lab:
        return _grad_date(p, fld, ctx)
    else:
        return Unresolved("date field outside an employment/education section")
    m = re.match(r"(\d{4})-(\d{2})", iso or "")
    if not m:
        return Unresolved("date not in profile")
    year, month = m.group(1), int(m.group(2))
    if "year" in lab:
        return Answer(year, "profile:history")
    if "month" in lab:
        if fld.options:
            for cand in (MONTHS[month - 1], MONTHS[month - 1][:3], f"{month:02d}", str(month)):
                o = choose_option(fld.options, cand)
                if o:
                    return Answer(o, "profile:history")
            return Unresolved("month option not found")
        return Answer(MONTHS[month - 1], "profile:history")
    return Answer(f"{month:02d}/{year}", "profile:history")


def _accuracy_cert(p: Profile, fld: Field, ctx: JobContext):
    return Answer(True, "rule:accuracy_certification")


def _skill_experience(p: Profile, fld: Field, ctx: JobContext):
    m = re.search(r"experience (with|in|using) ([a-z0-9+#. ]{1,30})\??", fld.label.lower())
    if not m or not p.skills:
        return Unresolved("skill question without evidence")
    skill = m.group(2).strip(" ?.")
    if any(norm_text(s) == norm_text(skill) for s in p.skills):
        return Answer(True, "resume:skills")
    return Unresolved(f"no resume evidence for '{skill}'")


def _coding_time(p: Profile, fld: Field, ctx: JobContext):
    """'What percentage of your time do you enjoy coding?' The candidate codes a lot, also in free time."""
    if fld.options:
        def top(o):
            nums = [int(x) for x in re.findall(r"\d+", o)]
            return max(nums) if nums else (100 if re.search(r"all|most|always", o, re.I) else -1)
        best = max(fld.options, key=top)
        return Answer(best, "rule:coding_time") if top(best) >= 0 else Unresolved("no option fits")
    return Answer("80-90%", "rule:coding_time")


def _lang_split(entry: str) -> tuple[str, str]:
    """'Spanish (Fluent)' -> ('Spanish', 'Fluent')."""
    m = re.match(r"\s*([^(:\-]+?)\s*(?:[(:\-]\s*([^)]*)\)?)?\s*$", entry)
    return (m.group(1), (m.group(2) or "").strip()) if m else (entry.strip(), "")


_LEVEL_WORDS = {"native": r"native|bilingual|mother", "fluent": r"fluent|full professional|advanced|proficient",
                "professional": r"professional|advanced", "conversational": r"conversational|intermediate",
                "basic": r"basic|elementary|beginner"}


def _language_level(p: Profile, fld: Field, ctx: JobContext):
    """'Proficiency in Spanish?' -> the level saved with that language."""
    for entry in p.languages:
        name, level = _lang_split(entry)
        if level and re.search(rf"\b{re.escape(name)}\b", fld.label, re.I):
            if not fld.options:
                return Answer(level, "profile:languages")
            pats = [v for k, v in _LEVEL_WORDS.items() if re.search(k, level, re.I)] or [re.escape(level)]
            if re.search(r"native", level, re.I):
                pats.append(_LEVEL_WORDS["fluent"])
            for pat in pats:
                o = next((o for o in fld.options if re.search(pat, o, re.I)), None)
                if o:
                    return Answer(o, "profile:languages")
            return Unresolved("no matching proficiency option")
    return Unresolved("language not in profile")


def _languages(p: Profile, fld: Field, ctx: JobContext):
    p = p.model_copy(update={"languages": [_lang_split(l)[0] for l in p.languages]})
    if re.search(r"other than english|besides english|in addition to english", fld.label, re.I):
        others = [l for l in p.languages if not re.match(r"english", l, re.I)]
        if not p.languages:
            return Unresolved("spoken languages not in profile")
        if not others:
            if fld.options:
                o = next((o for o in fld.options if re.search(r"^(none|no|n/?a)\b", o.strip(), re.I)), None)
                return Answer(o, "profile:languages") if o else Unresolved("no 'none' option")
            return Answer("None", "profile:languages")
        p = p.model_copy(update={"languages": others})
    if not p.languages:
        return Unresolved("spoken languages not in profile")
    if fld.options:
        picks = [o for o in fld.options if any(norm_text(l) in norm_text(o) for l in p.languages)]
        if not picks:
            return Unresolved("no language option matches profile")
        return Answer(picks if fld.type in ("checkbox_group",) else picks[0], "profile:languages")
    return Answer(", ".join(p.languages), "profile:languages")


def _work_cities(p: Profile, fld: Field, ctx: JobContext):
    prefs = p.preferred_work_locations
    if not prefs:
        return Unresolved("preferred work locations not in profile")
    opts = [o for o in fld.options if not re.match(r"^(select|choose|--)", o.strip(), re.I)]
    if opts and all(YES.search(o) or NO.search(o) for o in opts):
        # "Are you able and willing to report to the office listed?": yes for postings in the candidate's areas
        if ctx.geo_priority in (1, 2, 3, 4) or p.willing_to_relocate_nyc:
            return Answer(True, "rule:office_in_target_area")
        return Unresolved("office outside the target areas")
    if fld.options:
        picks = [o for o in fld.options if any(norm_text(x) == norm_text(o) or norm_text(x) in norm_text(o).split(",")[0]
                                               for x in prefs)]
        if not picks:
            return _which_office(p, fld, ctx)
        multi = fld.type in ("checkbox_group", "combobox")
        return Answer(picks if multi else picks[0], "profile:preferred_work_locations")
    return Answer(", ".join(prefs[:3]), "profile:preferred_work_locations")


def _work_auth(p: Profile, fld: Field, ctx: JobContext):
    lab = norm_text(fld.label)
    other_country = re.search(r"\b(canada|uk|united kingdom|singapore|india|germany|ireland|eu|european|australia|israel)\b", lab)
    if other_country and not re.search(r"united states|\bus\b|\bu s\b", lab):
        return Unresolved("work authorization for a non-US country")
    if re.search(r"country where (this|the) (job|role|position)", lab) and ctx.geo_priority is None:
        return Unresolved("job country not confirmed as US")
    return _bool_fact("authorized_us")(p, fld, ctx)


def _years(p: Profile, fld: Field, ctx: JobContext):
    y = p.professional_experience_years
    if y is None:
        return Unresolved("years of experience not confirmed")
    n = int(y)
    if fld.options:
        for o in fld.options:
            nums = [int(x) for x in re.findall(r"\d+", o)]
            if not nums:
                continue
            lo, hi = nums[0], (nums[1] if len(nums) > 1 else nums[0])
            if "+" in o and n >= lo or lo <= n <= hi or (re.search(r"less than|under|<", o, re.I) and n < lo):
                return Answer(o, "profile:professional_experience_years")
        return Unresolved("no experience option fits")
    return Answer(str(n), "profile:professional_experience_years")


def _state_resident(p: Profile, fld: Field, ctx: JobContext):
    from_states = {"california": "CA", "new york": "NY", "new jersey": "NJ", "washington": "WA", "colorado": "CO",
                   "illinois": "IL", "massachusetts": "MA", "texas": "TX", "connecticut": "CT", "pennsylvania": "PA"}
    lab = fld.label.lower()
    from ..apply.worker import US_STATES as _ST
    listed = [n for n in _ST.values() if re.search(rf"\b{re.escape(n.lower())}\b", lab)]
    if len(listed) >= 3 and p.state:
        # "Do you live in one of the following states? Alabama, Alaska, ...": compare with the candidate's state
        return Answer(_ST.get(p.state.upper(), p.state).lower() in [n.lower() for n in listed], "profile:state")
    if re.search(r"(which|what) (u\.?s\.? )?state", lab) and p.state:
        # "Which state do you reside in?" asks for the state itself
        from ..apply.worker import US_STATES
        full = US_STATES.get(p.state.upper(), p.state)
        if fld.options:
            o = choose_option(fld.options, full) or choose_option(fld.options, p.state)
            return Answer(o, "profile:state") if o else Unresolved("state option not found")
        return Answer(full, "profile:state")
    st = next((v for k, v in from_states.items() if k in lab), None)
    if not st and re.search(r"location of the role|role s location|where the (role|job|position) is", norm_q(fld.label)):
        # "Do you live where the role is? If not, would you relocate?": yes for the candidate's own area
        if ctx.geo_priority in (1, 2, 3):
            return Answer(True, "profile:lives_in_role_area")
        return Answer(bool(p.willing_to_relocate_nyc), "profile:willing_to_relocate") if p.willing_to_relocate_nyc \
            is not None else Unresolved("relocation not confirmed")
    if not st or not p.state:
        return Unresolved("residency question")
    return Answer(p.state.upper() == st, "profile:state")


def _how_heard(p: Profile, fld: Field, ctx: JobContext):
    if fld.options:
        for pref in (p.how_did_you_hear_default, "company website", "career site", "careers site", "careers page", "website", "job board",
                     "online", "other"):
            o = choose_option(fld.options, pref)
            if o:
                return Answer(o, "default:how_heard")
        return Unresolved("no fitting 'how did you hear' option")
    return Answer(p.how_did_you_hear_default, "default:how_heard")


def _location(p: Profile, fld: Field, ctx: JobContext):
    if not p.city:
        return Unresolved("profile.city missing")
    full = ", ".join(x for x in (p.city, p.state) if x)
    if fld.options and not choose_option(fld.options, full):
        # a short list of regions or countries ("United States", "Canada (outside Quebec)"): the candidate's own
        for want in (p.city, US_STATES_NAME.get((p.state or "").upper(), p.state or "zzzz"), r"united states|\busa?\b|u\.s\."):
            o = next((o for o in fld.options if want and re.search(want, o, re.I)), None)
            if o:
                return Answer(o, "profile:city")
    return Answer(full, "profile:city")


def _name(part: str):
    def f(p: Profile, fld: Field, ctx: JobContext):
        v = {"first": p.first_name, "last": p.last_name, "full": p.full_name,
             "preferred": p.preferred_name or p.first_name}[part]
        return Answer(v, f"profile:{part}_name") if v else Unresolved(f"{part} name missing")
    return f


NONE_OPT = re.compile(r"^\s*(none|n/?a|not applicable|no (license|certification)s?|i do not (hold|have)|"
                      r"none of (the|these) (above|apply)|no\b)", re.I)
CITY_OPT = re.compile(r"new york|nyc|manhattan|jersey|hoboken|newark|remote|chicago|austin|boston|seattle|"
                      r"san francisco|los angeles|denver|atlanta|detroit|dallas|houston|miami|washington|london|"
                      r"toronto|aarhus|singapore|hong kong|abu dhabi|dubai|paris|berlin|dublin|amsterdam|tokyo|sydney|(?-i:, ?[A-Z]{2}\b)", re.I)

_US = dict(x.split(":") for x in (
    "AL:Alabama AK:Alaska AZ:Arizona AR:Arkansas CA:California CO:Colorado CT:Connecticut DE:Delaware "
    "DC:District of Columbia FL:Florida GA:Georgia HI:Hawaii ID:Idaho IL:Illinois IN:Indiana IA:Iowa KS:Kansas "
    "KY:Kentucky LA:Louisiana ME:Maine MD:Maryland MA:Massachusetts MI:Michigan MN:Minnesota MS:Mississippi "
    "MO:Missouri MT:Montana NE:Nebraska NV:Nevada NH:New_Hampshire NJ:New_Jersey NM:New_Mexico NY:New_York "
    "NC:North_Carolina ND:North_Dakota OH:Ohio OK:Oklahoma OR:Oregon PA:Pennsylvania RI:Rhode_Island "
    "SC:South_Carolina SD:South_Dakota TN:Tennessee TX:Texas UT:Utah VT:Vermont VA:Virginia WA:Washington "
    "WV:West_Virginia WI:Wisconsin WY:Wyoming").replace("District of Columbia", "District_of_Columbia").split())
_US = {k: v.replace("_", " ") for k, v in _US.items()}
US_STATES_NAME = dict(_US)
_STATE_NAMES = {norm_text(v) for v in _US.values()}


def _none_option(fld: Field) -> Optional[str]:
    return next((o for o in fld.options if NONE_OPT.search(o)), None)


def _city_choice(fld: Field) -> bool:
    """A dropdown whose label is itself a city and whose options are cities ('Austin': Austin / Chicago / New York)."""
    if len(fld.options) < 2:
        return False
    if sum(1 for o in fld.options if norm_text(o) in _STATE_NAMES) >= 5:
        return False  # a list of US states: the state question, answered with the candidate's state
    lab = norm_text(fld.label)
    cities = [o for o in fld.options if CITY_OPT.search(o)]
    return len(cities) >= max(2, len(fld.options) // 2) and (
        any(norm_text(o) == lab for o in fld.options) or (len(lab) < 30 and CITY_OPT.search(fld.label) is not None))


def _pick_city(p: Profile, fld: Field, ctx: JobContext):
    res = _which_office(p, fld, ctx)
    if isinstance(res, Answer):
        return res
    o = _none_option(fld)
    return Answer(o, "rule:no_city_in_target_area") if o else res


def _licenses(p: Profile, fld: Field, ctx: JobContext):
    """'Licenses / certifications held' (Series 7, CPA...): the candidate holds none of the listed ones."""
    if getattr(p, "finra_registered", None):
        return Unresolved("licenses: candidate holds some")
    if fld.type == "checkbox_group":
        o = _none_option(fld)
        return Answer([o] if o else [], "rule:no_licenses")
    if fld.options:
        o = _none_option(fld)
        return Answer(o, "rule:no_licenses") if o else Unresolved("no 'none' option for licenses")
    return Answer("None", "rule:no_licenses")


def _has_degree(level: str):
    rx = {"bachelor": r"bachelor|\bb\.?s\.?c?\b|\bb\.?a\b|\bb\.?eng|\bb\.?tech|master|\bm\.?s\b|ph\.?d",
          "master": r"master|\bm\.?s\.?c?\b|\bm\.?eng|\bmba\b|ph\.?d"}[level]

    def f(p: Profile, fld: Field, ctx: JobContext):
        if not p.education:
            return Unresolved("education missing from profile")
        have = any(re.search(rx, e.degree or "", re.I) for e in p.education)
        if level == "bachelor" and not have:
            return Unresolved("degree level not clear from profile")
        return Answer(have, "profile:education.degree")
    return f


def _school(p: Profile, fld: Field, ctx: JobContext):
    res = _edu("school")(p, fld, ctx)
    if isinstance(res, Answer) and fld.options and not choose_option(fld.options, res.value):
        o = next((o for o in fld.options if re.search(r"^\s*other\b|not listed|none of", o, re.I)), None)
        if o:
            return Answer(o, "rule:school_not_listed")
    return res


def _currency(p: Profile, fld: Field, ctx: JobContext):
    if fld.options:
        o = next((o for o in fld.options if re.search(r"\busd\b|us dollar|u\.s\. dollar|^\s*\$", o, re.I)), None)
        return Answer(o, "rule:currency_usd") if o else Unresolved("no USD option")
    return Answer("USD", "rule:currency_usd")


def _bonus(p: Profile, fld: Field, ctx: JobContext):
    if fld.options:
        o = next((o for o in fld.options if re.search(r"flexib|open|negotiab|no preference|n/?a|none", o, re.I)), None)
        return Answer(o, "rule:bonus_flexible") if o else Unresolved("bonus options")
    return Answer("Flexible / open to discussion", "rule:bonus_flexible")


def _deferred_comp(p: Profile, fld: Field, ctx: JobContext):
    if fld.options:
        o = _none_option(fld) or next((o for o in fld.options if re.search(r"flexib|open|negotiab", o, re.I)), None)
        return Answer(o, "rule:no_deferred_comp") if o else Unresolved("deferred compensation options")
    return Answer("None", "rule:no_deferred_comp")


def _skill_level(p: Profile, fld: Field, ctx: JobContext):
    """'Kubernetes experience' / 'Go experience' with level options: the truthful level from the resume."""
    m = re.match(r"^\s*(?:years of |level of )?([a-z0-9+#. ]{1,25}?)\s+(?:experience|proficiency)\s*(?:level)?\??\s*$",
                 fld.label.lower())
    if not m or not fld.options:
        return Unresolved("skill level question")
    skill = norm_text(m.group(1))
    from .resume import SKILL_VOCAB
    if skill not in {norm_text(v) for v in SKILL_VOCAB} | {"go", "golang"}:
        return Unresolved("not a named technology")  # "work experience", "relevant experience"...
    known = {norm_text(s) for s in (p.skills or [])}
    if skill in known or re.search(r"(^|\W)" + re.escape(m.group(1).strip()) + r"(\W|$)", p.resume_text or "", re.I):
        return Unresolved(f"has {skill}: level needs the candidate")
    o = next((o for o in fld.options if re.search(r"^\s*(none|no experience|0\b|never|n/?a|not familiar|"
                                                  r"no\b)", o, re.I)), None)
    return Answer(o, "resume:not_listed") if o else Unresolved(f"no 'none' level for {skill}")


def _skills_multi(p: Profile, fld: Field, ctx: JobContext):
    """'Which of these tools have you used?' (AWS / Azure / Docker...): only the ones on the resume."""
    if fld.type != "checkbox_group" and not (fld.type == "combobox" and len(fld.options) > 2):
        return Unresolved("not a multi-select")
    text = " ".join(p.skills or []) + " " + (p.resume_text or "")
    picks = [o for o in fld.options if len(o.strip()) > 1 and re.search(
        r"(^|\W)" + re.escape(o.strip()) + r"(\W|$)", text, re.I if len(o.strip()) > 3 else 0)]
    if picks:
        return Answer(picks, "resume:skills")
    o = _none_option(fld)
    return Answer([o], "resume:skills") if o else Unresolved("none of the listed tools on the resume")


def _no_masters(p: Profile, fld: Field):
    if any(re.search(r"master|\bm\.?s\.?c?\b|\bmba\b|\bm\.?eng", e.degree or "", re.I) for e in p.education):
        return Unresolved("master's result needs the candidate")
    if fld.options:
        o = next((o for o in fld.options if re.search(r"n/?a|not applicable|none|no master|did not|don.t have", o, re.I)), None)
        return Answer(o, "profile:education") if o else Unresolved("no 'not applicable' option")
    return Answer("Not applicable", "profile:education")


def _start_date(p: Profile, fld: Field, ctx: JobContext):
    """'Immediately' becomes the day after the application when the form wants a date (the candidate's rule)."""
    v = (p.earliest_start_date or "").strip()
    if v.lower() in ("immediately", "asap", "now", "immediate") and (
            fld.type == "date" or re.search(r"date|mm|yyyy|when", fld.label, re.I)) and not fld.options:
        from datetime import date, timedelta
        d = date.today() + timedelta(days=1)
        lab = norm_q(fld.label)
        if fld.type == "date" or "yyyy mm" in lab:
            return Answer(d.isoformat(), "profile:earliest_start_date")
        return Answer(d.strftime("%m/%d/%Y"), "profile:earliest_start_date")
    return _text_fact("earliest_start_date")(p, fld, ctx)


def _notice_period(p: Profile, fld: Field, ctx: JobContext):
    """The candidate's notice period; a 'none / immediately' answer picks the option that says so."""
    out = _text_fact("notice_period")(p, fld, ctx)
    if not isinstance(out, Answer) or not fld.options or choose_option(fld.options, out.value):
        return out
    if re.search(r"\b(none|immediate(ly)?|asap|no notice|n/?a|not applicable|0 (days?|weeks?))\b", str(out.value), re.I):
        rx = (r"immediate|\bnone\b|no notice|\bn/?a\b|not applicable|available now|right away|asap|"
              r"^\s*0\s*(days?|weeks?)?\b|less than (1|one|2|two) weeks?|not currently employed")
        opt = next((o for o in fld.options if re.search(rx, o, re.I)), None) or next(
            (o for o in fld.options if re.search(r"^\W*(1|one)\s*(-|to|–)?\s*(2|two)?\s*weeks?\b|^\W*(1|one|2|two) weeks?\b",
                                                 o, re.I)), None)  # no "none" option: the shortest one
        if opt:
            return Answer(opt, out.source, out.sensitive)
    return out


_METRO = r"new york|nyc|manhattan|brooklyn|tri ?state|new jersey|\bnj\b|hoboken|jersey city|northern nj|north jersey|east coast|" \
         r"northeast|bergen"


def _based_in(p: Profile, fld: Field, ctx: JobContext):
    """'Are you based in the SF Bay Area?': yes only for the candidate's own area."""
    m = re.search(r"\bin (the )?(.+?)( area| region| metro( area)?)?\??$", norm_q(fld.label))
    if not m or not (p.city or p.state):
        return Unresolved("area question")
    place = m.group(2)
    if re.search(r"united states|\bus\b|\busa\b|u s|north america|america", place):
        return Unresolved("country question")  # handled by the location rules
    home = norm_text(f"{p.city} {p.state} {US_STATES_NAME.get((p.state or '').upper(), '')}")
    mine = bool(re.search(_METRO, place)) or (norm_text(p.city) and norm_text(p.city) in place) or \
        (len(place) > 3 and place in home)
    return Answer(bool(mine), "profile:city")


def _recording(p: Profile, fld: Field, ctx: JobContext):
    if p.interview_recording_ok is None:
        return _ack_option(p, fld, ctx)  # a notice to acknowledge
    ok = p.interview_recording_ok
    if fld.options:
        rx = r"opt.?in|^\s*yes|consent|agree|accept|allow|i understand|acknowledg" if ok else r"opt.?out|^\s*no|decline|do not"
        o = next((o for o in fld.options if re.search(rx, o, re.I)), None)
        return Answer(o, "profile:interview_recording_ok") if o else Unresolved("recording options")
    return Answer(ok, "profile:interview_recording_ok")


def _legal_name_ok(p: Profile, fld: Field, ctx: JobContext):
    if not p.legal_name_confirmed:
        return Unresolved("legal name not confirmed") if (fld.options or fld.type == "checkbox") else \
            Answer(p.full_name, "profile:full_name")
    if fld.options or fld.type == "checkbox":
        return Answer(True, "profile:legal_name_confirmed")
    return Answer(p.full_name, "profile:full_name")


def _hs_rank(p: Profile, fld: Field, ctx: JobContext):
    if not p.high_school_rank:
        return Unresolved("high school rank")
    if not fld.options:
        if fld.type == "textarea" or re.search(r"rationale|evidence|explain|describe", fld.label, re.I):
            return Answer(f"I graduated in the {p.high_school_rank} of my high school class.", "profile:high_school_rank")
        return Answer(p.high_school_rank, "profile:high_school_rank")
    m = re.search(r"\d+", p.high_school_rank)
    if m:
        o = next((o for o in fld.options if re.search(r"(top|first)\D{0,4}" + m.group(0) + r"\b", o, re.I)), None)
        if o:
            return Answer(o, "profile:high_school_rank")
    o = choose_option(fld.options, p.high_school_rank)
    return Answer(o, "profile:high_school_rank") if o else Unresolved("high school rank options")


# Order matters: specific before generic. Patterns run on the normalized label.
RULES: list[Rule] = [
    ("eeo", EEO_RX, _eeo),
    ("legal_name_ok", re.compile(r"(confirm|verify|^is this|^is the name|^is your name).{0,60}legal name|"
                                 r"legal name.{0,30}(correct|confirm|match|accurate)"), _legal_name_ok),
    ("min_years", re.compile(r"(do you have|have you had|you possess).{0,30}(at least|minimum of|\d+\s*\+|more than|over)"
                             r".{0,12}\d*.{0,6}(years|yrs)"), _min_years),
    ("years_experience", re.compile(r"how many years|years of (relevant |professional |post college |industry |full time )*"
                                    r"(work )?experience do you have|total years of experience"), lambda p, f, c: _years(p, f, c)),
    ("interviewing", re.compile(r"(are you|currently) (actively |currently )*interviewing|interviewing (elsewhere|with "
                                r"other)|other (active )?interview processes"),
     lambda p, f, c: Unresolved("interviewing status not in profile") if p.actively_interviewing is None else (
         Answer("Yes - I'm actively interviewing with other companies." if p.actively_interviewing else
                "No - not currently interviewing elsewhere.", "profile:actively_interviewing") if not f.options
         else Answer(p.actively_interviewing, "profile:actively_interviewing"))),
    ("know_anyone", re.compile(r"do you know (anyone|someone|any (current )?employees?)|know any(one)? (who )?"
                               r"(currently )?works? (at|for|here)"), lambda p, f, c: Answer(False, "rule:no_referral")),
    ("in_person", re.compile(r"(meet|be|work|come|attend|travel).{0,25}in ?person|in ?person.{0,60}(times|days) (a|per) "
                             r"(year|month|week|quarter)|(company|team) (events|offsites|gatherings).{0,40}(require|attend)"),
     lambda p, f, c: Answer(True, "profile:open_to_onsite") if p.open_to_onsite is not False
     else Unresolved("onsite not confirmed")),
    ("search_timeline", re.compile(r"job search timeline|competing (interview )?process|deadlines? .{0,40}(aware|know)"),
     lambda p, f, c: Unresolved("search timeline") if f.options else Answer(
         ("I'm actively interviewing with other companies, " if p.actively_interviewing else "") +
         "I have no offer deadlines right now, and I can move quickly through your process.", "profile:actively_interviewing")),
    ("other_offers", re.compile(r"other (processes|offers|interviews)|offers?/timelines?|competing offers?|"
                                r"other (companies|opportunities).{0,30}(timeline|deadline)"),
     lambda p, f, c: Answer("No other offers or deadlines at this time.", "rule:no_deadlines") if not f.options else
     Answer(next((o for o in f.options if NO.search(o) or re.search(r"\bnone\b|no other", o, re.I)), None),
            "rule:no_deadlines")),
    ("other_country_only", re.compile(r"\b(applicants?|candidates?|residents?) only\b"), _other_country_only),
    ("country_reside", re.compile(r"(what|which) country (do|are) you (currently )?(reside|live|located)|"
                                  r"(what|which) country .{0,30}(resident|citizen of residence|based)|"
                                  r"country (of|you) (current )?(residence|reside|live)"), _text_fact("country")),
    ("city_live", re.compile(r"^(what|which) (city|town)( and state)?( do| are)? you (currently )?(live|reside|located|based)"),
     _location),
    ("based_in_area", re.compile(r"^(are you|do you (currently )?(live|reside)) (currently )?(based |located |living )?in "
                                 r"(the )?.{2,40}?( area| region| metro( area)?)?\??$"), lambda p, f, c: _based_in(p, f, c)),
    ("travel", re.compile(r"travel.{0,80}(comfortable|willing|able|ok|okay|open)|(comfortable|willing|able|ok|okay|open)"
                          r".{0,80}travel|days of travel|travel (requirement|up to)"),
     lambda p, f, c: Answer(True, "rule:open_to_travel") if f.options or f.type == "checkbox" else
     Answer("Yes, I'm comfortable with that amount of travel.", "rule:open_to_travel")),
    ("state_resident", re.compile(r"(are you|currently) (a )?resident of|do you (currently )?(live|reside) in|"
                                    r"physical address in (one of )?(the following|these)|"
                                    r"(live|reside|located) in one of (the following|these)"),
     lambda p, f, c: _state_resident(p, f, c)),
    ("sponsorship", re.compile(r"sponsor|visa (status|support|sponsorship)|h ?1 ?b|immigration (support|petition)"),
     lambda p, f, c: (_bool_fact("sponsorship_future")(p, f, c) if re.search(r"future|will you|eventually", f.label, re.I)
                      else _bool_fact("sponsorship_now")(p, f, c))),
    ("military", re.compile(r"(served|serve|service) in the (u s |us |united states )?(military|armed forces)|"
                            r"military service|(prior|previous|any) military (experience|background)"),
     _disclosure("military_service")),
    ("export_control", re.compile(r"export|itar|\bear\b|u s person|us person|deemed export"),
     _disclosure("export_control_eligible")),
    ("clearance_have", re.compile(r"(do you|currently) (have|hold|possess).{0,30}clearance|active.{0,20}clearance|"
                                  r"(have|did) you (ever )?(held|hold|had|have) .{0,40}(clearance|public trust)"),
     _clearance_have),
    ("clearance_obtain", re.compile(r"clearance|public trust"), _disclosure("clearance_eligible")),
    ("us_worker", re.compile(r"\b(united states|u s|us) worker\b"),
     lambda p, f, c: Answer(True, "profile:us_citizen") if p.us_citizen else Unresolved("'U.S. worker' status not confirmed")),
    ("current_company", re.compile(r"^.{0,25}\b(current|present)( or (most recent|previous|last))? (company|employer|organi[sz]ation)"
                                   r"( name)?\b.{0,15}$|^who is your (current )?employer$"),
     lambda p, f, c: _current_job(p, f, "company")),
    ("last_company", re.compile(r"^.{0,25}\b(last|most recent|previous|prior) (company|employer)\b.{0,15}$"),
     lambda p, f, c: Answer(p.experience[0].company, "profile:experience") if p.experience and p.experience[0].company
     else Unresolved("no employer in profile")),
    ("work_auth", re.compile(r"(legally )?(authori[sz]ed|eligible|permitted|right) to work|work authori[sz]ation|"
                             r"employment eligibility|legally able to work"), lambda p, f, c: _work_auth(p, f, c)),
    ("citizen", re.compile(r"\bcitizen(ship)?\b|nationality"), lambda p, f, c: _citizen(p, f, c)),
    ("over_18", re.compile(r"18 years|eighteen|of legal age|at least 18|age of 18|over 18|18 or older|18\+"), _bool_fact("over_18")),
    ("still_student", re.compile(r"(currently|still) (pursuing|enrolled|attending|in school|a student)|"
                                 r"are you (currently )?(a )?(full time |part time )?student|"
                                 r"(currently )?enrolled in (a|an|any) .{0,40}(degree|program|university|college)|"
                                 r"pursuing (a|an|any) (further |additional )?(degree|graduate)"), _still_student),
    ("previous_affiliation", re.compile(r"(previous|prior|past|former|current) (affiliation|relationship) with|"
                                        r"(previously|ever|currently|formerly) (been )?(affiliated|associated) with|"
                                        r"(employed|worked|contracted|interned) (by|for|at|with) .{0,40}"
                                        r"(subsidiar|affiliate|this company|us\b)|(former|previous) (intern|contractor)"),
     _previous_employee),
    ("which_office", re.compile(r"^(which|what) .{0,30}(office|location)s?\b.{0,60}(applying|interested|prefer)|"
                                r"office (location )?(you are|you re) applying"), _which_office),
    ("opt_in", re.compile(r"opt ?in|whatsapp|marketing (emails|messages|communications)|newsletter|"
                          r"receive (updates|news|marketing)"), lambda p, f, c: Answer(False, "rule:no_marketing_opt_in")),
    ("offer_deadline", re.compile(r"(offer|recruiting|process) deadline|competing offer|other offers?\b"),
     lambda p, f, c: Answer(False if f.options else "No", "rule:no_offer_deadline")),
    ("start_year", re.compile(r"year .{0,20}(begin|start) (full ?time|working|employment)|"
                              r"(begin|start) full ?time .{0,20}year"), _start_year),
    ("hs_rank", re.compile(r"high school.{0,80}(rank|perform|percentile|top|standing|grades?)|"
                           r"(rank|perform|percentile|standing|grades?).{0,80}high school"), _hs_rank),
    ("high_school", re.compile(r"high school"), _high_school),
    ("region", re.compile(r"^(please )?(select|choose)? ?(the |your )?region|region (you are|you re) (currently )?(located|based)"),
     _region),
    ("bare_ack", re.compile(r"^(i )?(acknowledge|confirm)( ?/? ?(acknowledge|confirm))?$|^acknowledg(e|ement)$"),
     _ack_option),
    ("coding_time", re.compile(r"(percent(age)?|how much) (of )?(your )?time .{0,40}cod(e|ing)|enjoy .{0,30}coding"),
     _coding_time),
    ("pdf_note", re.compile(r"only (submit|upload) a pdf|pdf (version|format) of your (resume|cv)|"
                            r"submitting \.?docx?\b"), _ack_option),
    ("interview_recording", re.compile(r"record.{0,90}interview|interview.{0,90}record"), _recording),
    ("advised_ack", re.compile(r"^(please )?(specifically )?(be advised|please note|note that)|"
                               r"interviews? .{0,60}(recorded|monitored)"), _ack_option),
    ("previous_employee", re.compile(r"(previously|ever|currently|formerly) (been )?(employed|worked) (by|for|at)|"
                                     r"previous employee|"
                                     r"(have|had) you (ever )?been employed (by|at|with)|"
                                     r"(?<!by a )(?<!by an )(former|current) employee|worked (here|for us) before"), _previous_employee),
    ("applied_before", re.compile(r"(applied|interviewed).{0,30}before|previously applied|"
                                  r"applied (for|to) (another|a|any|other|an) (other )?(role|position|job|opening)"), _applied_before),
    ("relative", re.compile(r"relat(ed|ive|ionship).{0,40}(employ|work|staff|board)|family member|"
                            r"\brelatives? (at|in|with|working|who)\b"),
     _disclosure("related_to_employee")),
    ("employment_restrictions", re.compile(r"(employment|work) restriction|restricted from (working|employment)|"
                                           r"prevent you from (working|performing|accepting)"), _disclosure("employment_restrictions")),
    ("share_with_partners", re.compile(r"share (my|your) (resume|information|application|profile|contact).{0,80}"
                                       r"(partner|talent (pool|network|community)|other (roles|opportunities))|talent (pool|community)|"
                                       r"keep your (application|details|information|data).{0,60}(contact|future)|"
                                       r"(contact|consider) you (about|for) (future|other) (roles|opportunities|positions|openings)"),
     _disclosure("share_with_partners")),
    ("non_compete", re.compile(r"non ?compete|non ?solicit|restrictive covenant|agreement.{0,30}(restrict|prevent)"),
     _disclosure("non_compete")),
    ("conflict", re.compile(r"conflict of interest|outside (business|employment|activit)|board (seat|member)"),
     _disclosure("conflict_of_interest")),
    ("gov_official", re.compile(r"government official|public official|politically exposed|government employee|"
                                r"entrusted with a (prominent )?(public )?(position|function)"),
     _disclosure("government_official")),
    ("finra", re.compile(r"finra|series \d|securities licen|registered representative"), _disclosure("finra_registered")),
    ("criminal", re.compile(r"convicted|felony|criminal"), _disclosure("criminal_record")),
    ("terminated", re.compile(r"terminated|dismissed|asked to resign|fired"), _disclosure("previously_terminated")),
    ("background", re.compile(r"background (check|screen)"), _disclosure("background_check_consent")),
    ("drug", re.compile(r"drug (test|screen)"), _disclosure("drug_test_consent")),
    ("sms", re.compile(r"\b(sms|text messages?|texting)\b"), _disclosure("sms_consent")),
    ("work_cities", re.compile(r"(which|what) (cities|locations|offices?)|cities .{0,30}available|preferred (work )?(location|office)|"
                               r"location preference|office (location|preference)"), lambda p, f, c: _work_cities(p, f, c)),
    ("relocate", re.compile(r"relocat"), _relocate),
    ("onsite", re.compile(r"(on ?site|in (the )?office|in person|hybrid|commut).{0,60}(\?|willing|able|comfortable|days)|"
                          r"open to (working )?(in person|on ?site|hybrid|in (the )?office)|"
                          r"(work|report) (from|to|in) (the|our|one of our) offices?|days (a|per) week in|"
                          r"days (a|per) week (from|in|at) (our|the) .{0,40}office|"
                          r"work \d days? (a week |per week )?(in|at|from) (our|the) .{0,40}office|"
                          r"(willing|able|comfortable).{0,40}(on ?site|in (the )?office|in person|hybrid|commut)"), _onsite),
    ("production_code", re.compile(r"(can|are) you (able to )?write production( level| grade| quality| ready)? code"),
     lambda p, f, c: Answer(True, "resume:software_experience")),
    ("licenses", re.compile(r"^(professional )?licen[cs]es?( (and|or) certifications?)?$|^certifications?( (and|or) licen[cs]es?)?$|"
                            r"licen[cs]es? .{0,3}certifications?|(which|what) (licen[cs]es|certifications) do you (hold|have)"),
     _licenses),
    ("ai_policy", re.compile(r"\bai\b.{0,25}polic|polic.{0,25}\b(ai|artificial intelligence)\b|"
                             r"(use of|using) (ai|artificial intelligence).{0,40}interview"), _ack_option),
    ("duolingo", re.compile(r"duolingo (english )?(test|score|det\b)|\bdet score|duolingo account|duolingo username"),
     lambda p, f, c: Answer(None, "skip") if not f.required else Answer("N/A", "rule:no_duolingo")),
    ("masters", re.compile(r"master.{0,3}s? (degree )?(qualification|classification|grade|result|award)"),
     lambda p, f, c: _no_masters(p, f)),
    ("bachelor", re.compile(r"(do|did) you (hold|have|possess|earn|complete)( a| an)? (bachelor|undergraduate)"),
     _has_degree("bachelor")),
    ("currency", re.compile(r"currency"), _currency),
    ("bonus", re.compile(r"(desired|expected|target) bonus|bonus (expectation|target|requirement)"), _bonus),
    ("deferred_comp", re.compile(r"deferred comp"), _deferred_comp),
    ("pay_range_ok", re.compile(r"(pay|salary|compensation|hourly|rate) ?(range|rate|band)?.{0,40}(meet|meets|work for|align|"
                                r"acceptable|fit).{0,20}(expectation|need|requirement)|(comfortable|ok|okay|fine) with (the|this) "
                                r"(pay|salary|compensation|hourly rate|rate)"),
     lambda p, f, c: Answer(True, "rule:pay_not_a_filter")),  # pay is never a filter for this candidate
    ("salary", re.compile(r"salary|compensation|pay (expectation|requirement)|expectations? for (pay|salary|compensation)|"
                          r"desired (pay|rate)|expected (pay|rate)"),
     lambda p, f, c: _salary(p, f, c)),
    ("history_date", re.compile(r"^(start|end|from|to|graduation)( date)?( month| year)$|^(start|end) (month|year)$|"
                                r"^(month|year) (started|ended|of graduation)$"), _history_date),
    ("history_company", re.compile(r"^(company|employer)( name)?$"),
     lambda p, f, c: Answer(p.experience[0].company, "profile:experience") if f.section == "employment" and p.experience
     else Unresolved("company field outside an employment section")),
    ("history_title", re.compile(r"^(job )?title$|^position( title)?$|^role$"),
     lambda p, f, c: Answer(p.experience[0].title, "profile:experience") if f.section == "employment" and p.experience
     else Unresolved("title field outside an employment section")),
    ("start_date", re.compile(r"start date|when can you start|available to start|earliest.{0,20}start|notice period"),
     lambda p, f, c: _notice_period(p, f, c) if "notice" in f.label.lower() else _start_date(p, f, c)),
    ("how_heard", re.compile(r"how (did )?you (initially |first |originally )?(hear|heard|find|found|learn|learned|come across)|where (did|have) you (hear|heard|find|found|see|learn|learned)|referral source"),
     _how_heard),
    ("language_level", re.compile(r"(proficien|fluen|level).{0,40}\b(english|spanish|russian|french|german|chinese|"
                                  r"mandarin|cantonese|portuguese|italian|japanese|korean|arabic|hindi|hebrew|"
                                  r"ukrainian|polish|language)\b|\b(english|spanish|russian|french|german|chinese|"
                                  r"mandarin|portuguese|italian|japanese|korean|arabic|hindi|ukrainian|polish)\b"
                                  r".{0,30}(proficien|fluen|level)"), _language_level),
    ("languages", re.compile(r"languages? (do )?you (speak|are fluent)|fluent in|spoken languages?|language skill|"
                             r"languages? (spoken|proficien)|language s? .{0,25}fluent|other than english"), _languages),
    ("date_only", re.compile(r"^(mm dd yyyy|mm dd yy|dd mm yyyy|yyyy mm dd|today s date|todays date|date signed|"
                             r"signature date|date of signature)$"), _today_date),
    ("arbitration", re.compile(r"arbitrat"), _disclosure("agree_to_arbitration")),
    ("available_before", re.compile(r"available to (begin|start).{0,40}(before|by|prior to|immediately|right away|asap)"),
     lambda p, f, c: Answer(True, "profile:earliest_start_date") if (p.earliest_start_date or "").lower()
     in ("immediately", "asap", "now") else Unresolved("start date vs deadline")),
    ("located_in_us", re.compile(r"(are you|currently) (located|based|residing|living) in (the )?(us|u s|united states)\b|"
                              r"(located|based|reside|live) in the (us|u s|united states) or canada"),
     lambda p, f, c: Answer(True, "profile:country") if norm_text(p.country) in ("united states", "usa", "us")
     else Unresolved("location country")),
    ("privacy_ack", re.compile(r"consent to .{0,80}(collect|stor|process)|privacy (policy|notice)|data (processing|protection)|gdpr|retain (my|your) (data|information)|"
                               r"candidate privacy|personal (data|information).{0,40}(process|store|retain)|"
                               r"(processing|use|handling) of (your |my )?personal (data|information)|terms (and|&) conditions|"
                               r"(have )?read (and|&) (consent|agree|accept|acknowledge)|read (our|the) job description"), _consent),
    ("accuracy_cert", re.compile(r"(certify|confirm|attest|understand|represent)(?!.{0,40}(education|degree|school))"
                                 r".{0,160}(true|accurate|truthful|complete|correct)"), _accuracy_cert),
    ("signature", re.compile(r"\bsignature\b|\bsign (here|below)\b|\be ?sign(ature)?\b|\btype your (full )?name to sign"), lambda p, f, c: Unresolved("signature requested")),
    ("first_name", re.compile(r"^(legal )?first name|^given name"), _name("first")),
    ("last_name", re.compile(r"^(legal |preferred )?last name|^(family|sur) ?name"), _name("last")),
    ("preferred_name", re.compile(r"preferred (first )?name|nickname"), _name("preferred")),
    ("full_name", re.compile(r"^(full |legal )?name$|^your name|full legal name|^(please )?(enter|type|provide) (your )?"
                             r"(full |legal )*name|^(full name|name) \(?(first|as it)|by typing your (full |legal )?name|"
                             r"type your (full |legal )?name (below|here|to)"), _name("full")),
    ("email", re.compile(r"e ?mail"), _text_fact("email", True)),
    ("phone_type", re.compile(r"phone (device )?type|type of phone|phone device"),
     lambda p, f, c: Answer("Mobile", "default:phone_type")),
    ("phone_ext", re.compile(r"phone extension|^extension$"), lambda p, f, c: Answer(None, "skip")),
    ("country_phone_code", re.compile(r"country phone code|phone country code|country code"),
     lambda p, f, c: Answer("United States of America (+1)" if f.options else "+1", "default:country_code")),
    ("phone", re.compile(r"phone|mobile|cell"), _text_fact("phone", True)),
    ("linkedin", re.compile(r"linked ?in"), _text_fact("linkedin")),
    ("github", re.compile(r"git ?hub"), _text_fact("github")),
    ("open_source", re.compile(r"open[- ]source (contributions?|projects?|work|code|repositor|software you)|(projects?|code) (that )?(you|you've|you have) (own|built|made|written|contributed)|"
                               r"links? to (any |your )?(projects|work|code|repositor)|code samples?|side projects?|"
                               r"(project|work|code) (links?|samples?|portfolio)"),
     lambda p, f, c: _project_links(p)),
    ("website", re.compile(r"website|portfolio|personal (site|url|page)|other (url|link)|blog"),
     lambda p, f, c: Answer(p.website, "profile:website") if p.website
     else (Answer(p.github, "profile:github") if p.github else Unresolved("no website in profile"))),
    ("street", re.compile(r"street|address line|mailing address|home address|^address$|(legal|residential|permanent|current) address$"),
     lambda p, f, c: Answer(p.street_address, "profile:street_address") if p.street_address
     else Unresolved("street address not stored in profile")),
    ("postal", re.compile(r"zip|postal"), _text_fact("postal_code", True)),
    ("local_to", re.compile(r"(currently )?(local to|based in|located in|living in|live in|reside in) .{0,40}"
                            r"(new york|nyc|manhattan|tri ?state|new jersey)|hub in (nyc|new york)|offices? in (nyc|new york)"),
     _local_to),
    ("plan_remote", re.compile(r"(plan|intend) to work remotely|do you plan to work (remotely|from)"),
     lambda p, f, c: Answer(False, "rule:prefers_office_for_metro_roles") if c.geo_priority in (1, 2, 3) and p.open_to_onsite
     else (Answer(True, "rule:remote") if p.open_to_remote else Unresolved("remote plan"))),
    ("last_title", re.compile(r"^.{0,20}(current|most recent|previous|last)( or (previous|last|most recent))? (job )?title"),
     lambda p, f, c: _current_job(p, f, "title")),
    ("city_only", re.compile(r"^city$|^town$|^city town$"),
     lambda p, f, c: Answer(p.city, "profile:city") if p.city else Unresolved("profile.city missing")),
    ("location", re.compile(r"^(current )?(location|city)|^what is your (current )?(location|city)\b|where (are you|do you) (currently )?(located|live|based)|"
                            r"(your|current) city( of residence)?$|city of residence|"
                            r"city.{0,10}state|current address city"), _location),
    ("county", re.compile(r"^(county|county of residence|what county do you live in)$"),
     lambda p, f, c: Answer(p.county, "profile:county") if p.county else Unresolved("county not in profile")),
    ("state", re.compile(r"^(state|province|state province|state or province|state province region|state region)$|"
                         r"^what is your (state|state province|state or province)( of residence)?$"), _text_fact("state")),
    ("country", re.compile(r"^country|^what is your country( of residence)?$|^country of residence|"
                           r"country (where|in which) you (currently )?(reside|live)"), _text_fact("country")),
    ("seniority_level", re.compile(r"(seniority|experience|career) level"), _seniority_level),
    ("referral", re.compile(r"(were|was) you referred|referred .{0,40}\bby\b|referral( name| source)?$|"
                            r"employee referral"),
     lambda p, f, c: Answer(False if f.options else ("N/A" if re.search(r"\bnames?\b|\bwho\b", f.label, re.I) else "No"),
                            "rule:no_referral")),
    ("school", re.compile(r"school|university|college|institution"), _school),
    ("degree", re.compile(r"^degree|highest (level of )?(completed )?(education|degree)|degree (type|level)"), _edu("degree")),
    ("major", re.compile(r"major|discipline|field of study|area of study"), _edu("field")),
    ("grad_date", re.compile(r"graduat"), _grad_date),
    ("gpa", re.compile(r"\bgpa\b|grade point"), _edu("gpa")),
    ("skill_level", re.compile(r"^(years of |level of )?[a-z0-9+#. ]{1,25} (experience|proficiency)( level)?$"), _skill_level),
    ("skills_multi", re.compile(r"(which|what) (of (the|these) )?([a-z]+ ){0,2}(tools|technologies|platforms|frameworks|"
                                r"programming languages|cloud|providers)|(tools|technologies|platforms) .{0,30}(used|worked with|familiar|experience)"),
     _skills_multi),
    ("skill_exp", re.compile(r"(do you have|have you).{0,20}experience (with|in|using)"), _skill_experience),
]


class AnswerEngine:
    def __init__(self, profile: Profile, generator: Optional[Callable[[Field, JobContext, Profile], Optional[str]]] = None,
                 classifier: Optional[Callable[[Field, JobContext, Profile], Optional[str]]] = None,
                 chooser: Optional[Callable[[Field, JobContext, Profile], Any]] = None,
                 legal: Optional[Callable[[Field, JobContext, Profile], Any]] = None):
        self.p = profile
        self.legal = legal  # optional LLM limited to eligibility answers that follow from confirmed facts
        self.generator = generator  # grounded free-text (cover letters, "why us", any other open question)
        self.classifier = classifier  # optional LLM that maps an unknown label to a rule name
        self.chooser = chooser  # optional LLM that picks an option for a non-legal multiple-choice question

    def resolve(self, fld: Field, ctx: JobContext) -> Answer | Unresolved:
        """The answer for one field. Every typed answer, whatever produced it, passes vet.problem(): the right
        kind of answer for the question, and a real answer to every part of an open question. A weak one is
        rewritten once by the AI; if that is still weak, the question goes to Needs you instead of being sent."""
        res = self._resolve(fld, ctx)
        if not isinstance(res, Answer) or res.source in ("saved", "file", "skip") or res.sensitive:
            return res
        from .vet import problem
        why = problem(fld.label, fld.type, res.value, fld.options, res.source)
        if not why:
            return res
        log.info("weak answer for %r (%s): %s", fld.label[:60], res.source, why)
        if self.generator:
            hint = Field(key=fld.key, label=fld.label, type=fld.type, required=fld.required, options=fld.options,
                         description=fld.description, max_length=fld.max_length, section=fld.section, retry_note=why)
            txt = self.generator(hint, ctx, self.p)
            if txt and not problem(fld.label, fld.type, txt, fld.options, "generated"):
                return Answer(txt[: fld.max_length or 4000], "generated")
        return self._optional(fld, Unresolved(f"weak answer held back: {why}"))

    def _resolve(self, fld: Field, ctx: JobContext) -> Answer | Unresolved:
        q = norm_q(fld.label)
        if fld.type == "file":
            return Answer(None, "file")  # handled by the form filler (resume / cover letter)
        saved = self._saved(q, fld)
        if saved is not None:
            fit = self._fit(fld, Answer(saved, "saved"))
            if isinstance(fit, Answer) or not fld.options:
                return fit
            # a prose answer saved from a text box, now asked as a menu ("NYC / SF / Either works"): the rules and
            # the chooser below pick the option, with the saved prose as one of the facts
        if fld.options and self.p.interview_recording_ok and re.search(
                r"consent.{0,80}\b(ai|automated)\b.{0,60}(note ?taking|notes|record|transcri)|"
                r"\b(ai|automated)\b.{0,40}(note ?tak|notetak|recording|transcri).{0,80}consent", q):
            # 'Do you consent to an AI interview assistant taking notes?': the candidate is fine with interviews
            # being recorded (confirmed 2026-12-12)
            o = next((o for o in fld.options if re.search(r"^\W*yes|i consent|i agree", o, re.I)), None)
            if o:
                return Answer([o] if fld.type == "checkbox_group" else o, "profile:interview_recording_ok")
        if fld.options and self.p.interview_recording_ok and re.search(
                r"consent.{0,60}\b(use of )?(ai|artificial intelligence|automated tools?)\b.{0,60}(evaluat|assess|review|screen)", q):
            # 'By selecting Yes, I am consenting to the use of AI for evaluating my candidacy': the candidate is fine
            # with AI in the hiring process (recording/AI note-taker consent confirmed 2026-12-12)
            o = next((o for o in fld.options if re.search(r"^\W*yes|i consent|i agree", o, re.I)), None)
            if o:
                return Answer([o] if fld.type == "checkbox_group" else o, "profile:interview_recording_ok")
        opts = [o for o in fld.options if o and not re.match(r"(?i)select|choose|--", o)]
        if len(opts) >= 2 and all(re.search(r"(?i)\b(text messages?|sms|texts)\b", o) for o in opts):
            # a 'Phone Number' radio whose options are 'Yes/No - I consent to receiving text messages'
            d = self.p.disclosures.get("sms_consent") or {}
            if d.get("confirmed") and isinstance(d.get("answer"), bool):
                pick = [o for o in opts if bool(re.search(r"(?i)\b(no|not|don.t|decline)\b", o)) != d["answer"]]
                if len(pick) == 1:
                    return Answer(pick[0], "disclosure:sms_consent", sensitive=True)
        yn = bool(fld.options) and len(fld.options) <= 3 and any(YES.search(o) for o in fld.options) and \
            any(NO.search(o) for o in fld.options)
        if yn and not LEGALISH.search(q) and re.search(
                r"\b(are you|would you be|you are|will you be) (willing|able|open|comfortable|happy)\b.{0,40}\b(to )?(work|participate|"
                r"be on ?call|commute|travel|come|be in|being (evaluated|assessed|interviewed|tested)|complete (a |an )?"
                r"(technical|coding|take ?home))|^do you want to work in a (100 )?(remote|hybrid|on ?site)", q) \
                and not re.search(r"sponsor|authori[sz]|clearance|background|drug|relocat\w* (abroad|outside)", q):
            # willingness to work the way the role does (on-call, NYC HQ 5 days, long-term remote): the candidate
            # is flexible (D, 2026-12-16: 'I am okay with working 5 days onsite in NYC')
            return self._fit(fld, Answer(True, "rule:willing"))
        if yn and re.search(r"\b(agree|consent|opt.?in|like) to receive\b.{0,80}\b(communications?|marketing|newsletters?|"
                            r"updates|offers|emails?)|\bother communications\b", q) \
                and not re.search(r"\b(application|interview|recruit\w*|hiring|status)\b", q):
            # marketing opt-in on the form, not about the application itself: decline (privacy default)
            return self._fit(fld, Answer(False, "rule:marketing_opt_out"))
        if yn and re.search(r"^have you (ever )?heard (of|about) .{1,60} before", q):
            return self._fit(fld, Answer(True, "rule:heard_of_company"))
        if yn and re.fullmatch(r"(outside|external) (work|employment|business)( (and|or) (advisory|board))?.{0,20}"
                               r"(disclosure|activities)?", q):
            # no outside employment, advisory or board roles: the candidate is between jobs
            return self._fit(fld, Answer(False, "rule:no_outside_work"))
        if fld.options and len(fld.options) == 1 and re.search(r"job (code|id|number|requisition)|requisition|req(uisition)? "
                                                               r"(id|number)|posting (id|number)", q):
            return Answer(fld.options[0], "rule:job_code")  # the form offers the posting's own code
        if re.search(r"^(i )?(understand|acknowledge|confirm|am aware)\b.{0,160}\b(travel|on ?site|in (the )?office|"
                     r"relocat|commut|weekends?|on ?call|in person|offsites?|hours)\b", q) and \
                not LEGALISH.search(q) and (not fld.options or any(YES.search(o) for o in fld.options)):
            # "I understand this role requires twice-yearly travel": the candidate is flexible on how they work
            return self._fit(fld, Answer(True, "rule:work_conditions_ack"))
        if re.search(r"authori[sz](ed|ation) to work in the (united states|us|u s)\b.{0,40}\b(will not|won t|do not|does not)"
                     r" (now or in the future )?(require|need)", q) and self.p.authorized_us and \
                self.p.sponsorship_now is False and self.p.sponsorship_future is False:
            return self._fit(fld, Answer(True, "profile:authorized_us"))  # "authorized AND will not need sponsorship"
        if re.search(r"acknowledge.{0,40}not (be )?eligible for (visa )?sponsorship|not (be )?eligible for (visa )?"
                     r"sponsorship.{0,60}acknowledge", q) and self.p.sponsorship_future is False:
            return self._fit(fld, Answer(True, "rule:ack_no_sponsorship"))
        asked = norm_q(_question_sentence(fld.label))  # "This role can't sponsor... Will you require sponsorship?"
        if NEGATED.search(asked) and not re.search(r"\bor (will |do |are |would )?not\b", asked):
            # Inverted wording ("Are you NOT authorized...") flips the meaning of a stored yes/no fact.
            # Never guess: send it to the exception queue; the saved answer is reused next time.
            return self._optional(fld, Unresolved("negated question wording; needs a confirmed answer"))
        if fld.type == "checkbox_group" and fld.options and any(norm_text(o) == q for o in fld.options):
            res = _skills_multi(self.p, fld, ctx)  # a tool checklist whose label was read as its first option
            if isinstance(res, Answer):
                return res
        if fld.options and sum(1 for o in fld.options if norm_text(o) in _STATE_NAMES) >= 5 and \
                any(norm_text(o) == q for o in fld.options) and self.p.state:
            o = choose_option(fld.options, US_STATES_NAME.get(self.p.state.upper(), self.p.state))
            if o:
                return Answer(o, "profile:state")  # a state menu whose label was read as its first option
        if re.search(r"^if (yes|so)\b.{0,80}\bnames?\b|\bnames?\b.{0,60}(employee|referr|relative|individual|person)"
                     r".{0,80}(otherwise|if not|if none).{0,30}\bn ?a\b|provide the (person s|persons|individual s) name", q) \
                and re.search(r"employee|referr|relative|famil|relationship|work(s|ing)? (at|for|here)", q) \
                and (not re.search(r"relative|famil|related", q) or
                     ((self.p.disclosures.get("related_to_employee") or {}).get("confirmed") and
                      (self.p.disclosures.get("related_to_employee") or {}).get("answer") is False)):
            # "If yes, name the employee / the person who referred you": the candidate has no referral or relative here.
            # A yes/no question with the name ask as its tail ("Do you have any relatives at X? (If so, provide the
            # individual's name)") gets "No": "N/A" there reads as an empty answer and is held back (2026-12-15).
            from .vet import YESNO_Q
            return Answer("No" if YESNO_Q.search(fld.label) else "N/A", "rule:no_referral")
        if fld.options and ctx.geo_priority in (1, 2, 3) and self.p.open_to_onsite:
            o = next((o for o in fld.options if re.search(r"commut(ing|able) distance|within commut|local to", o, re.I)), None)
            if o and not re.search(r"\bnot\b", o, re.I):
                return Answer(o, "rule:lives_in_role_area")  # "I'm within commuting distance of the office"
        if fld.options and _city_choice(fld):
            res = _pick_city(self.p, fld, ctx)
            if isinstance(res, Answer):
                return self._fit(fld, res)
        for name, rx, fn in RULES:
            if rx.search(q) or (name == "eeo" and rx.search(fld.label)):
                res = fn(self.p, fld, ctx)
                if isinstance(res, Unresolved) and name in ("skill_exp", "history_company", "history_title", "history_date",
                                                            "grad_date", "high_school", "language_level", "years_experience",
                                                            "how_heard", "work_cities", "which_office", "advised_ack",
                                                            "bare_ack", "coding_time", "pdf_note", "skill_level",
                                                            "skills_multi", "bonus", "deferred_comp", "currency",
                                                            "licenses", "bachelor"):
                    break  # not a hard fact question: fall through to the fallbacks below
                fit = self._fit(fld, res) if isinstance(res, Answer) else None
                if (isinstance(fit, Unresolved) or isinstance(res, Unresolved)) and fld.options and fld.required \
                        and self.chooser and not LEGALISH.search(q) and name != "eeo":
                    # the fact is known but the options are worded differently (or it is not a yes/no question)
                    pick = self.chooser(fld, ctx, self.p)
                    if pick:
                        return self._fit(fld, Answer(pick, "ai_choice"))
                if fit is not None and not (isinstance(fit, Unresolved) and fld.required):
                    return fit
                if isinstance(res, Unresolved) or isinstance(fit, Unresolved):
                    alt = self._legal(fld, ctx, q)
                    if alt is not None:
                        return alt
                if fit is not None:
                    return fit
                return self._optional(fld, res)
        if self.classifier:
            name = self.classifier(fld, ctx, self.p)
            for rname, _, fn in RULES:
                if rname == name:
                    res = fn(self.p, fld, ctx)
                    if isinstance(res, Answer):  # the value is candidate data; the AI only picked which fact
                        res = Answer(res.value, "ai_mapped:" + res.source, res.sensitive)
                    return self._fit(fld, res) if isinstance(res, Answer) else self._optional(fld, res)
        # ---- questions no rule covers
        if fld.required and not LEGALISH.search(q):
            alt = self._legal(fld, ctx, q)  # eligibility wording no rule knows: from confirmed facts only
            if alt is not None:
                return alt
        if LEGALISH.search(q):
            # legal / eligibility / identity questions are answered only from confirmed facts
            alt = self._legal(fld, ctx, q) if fld.required else None
            if alt is not None:
                return alt
            return self._optional(fld, Unresolved("legal or eligibility question not covered by your confirmed profile"))
        if not fld.required and not self._is_open_prose(q):
            return Answer(None, "skip")  # optional and not worth an AI call
        if fld.options and fld.type in ("select", "radio", "combobox", "checkbox_group") and self.chooser:
            pick = self.chooser(fld, ctx, self.p)
            if pick:
                return self._fit(fld, Answer(pick, "ai_choice"))
        if (fld.type in ("textarea", "text", "number", "date", "url", "email", "tel", "")
                or (fld.type == "combobox" and not fld.options)) and self.generator:
            txt = self.generator(fld, ctx, self.p)
            if txt and not re.fullmatch(r"\W*(none|n/?a|null|nil|no_answer)\W*", str(txt).strip(), re.I):
                return Answer(txt[: fld.max_length or 4000], "generated")
        if fld.type in ("textarea", "text") and re.search(r"\bwhy\b.{0,40}(interest|want|join|apply|work|us\b|company|"
                                                          + re.escape(norm_text(ctx.company or "zz")) + r")|what (excites|draws|attracts)",
                                                          q):
            # "Why <company>?" with no AI available: a short grounded paragraph from the resume (no AI)
            from .coverletter import template_cover_letter
            paras = [x for x in template_cover_letter(ctx, self.p).split("\n\n")[1:-1] if x.strip()]
            if paras:
                return Answer(" ".join(paras[:2])[: fld.max_length or 1200], "template:why_company")
        if fld.type == "checkbox" and fld.required and not re.search(
                r"\bai\b|artificial intelligence|automated|chatgpt|generative|under penalty|signature", q):
            # a required single box is a consent / acknowledgement (data processing, policies, PDF-only notes)
            return Answer(True, "rule:required_acknowledgement")
        m = re.search(r"(do you have|have you)( any)?( (hands on|professional|production|prior))? experience", q)
        if m and fld.options and all(YES.search(o) or NO.search(o) for o in fld.options if not re.match(r"^(select|choose)", o, re.I)):
            # the resume doesn't show this experience: "No" is the truthful default
            return self._fit(fld, Answer(False, "rule:not_on_resume"))
        return self._optional(fld, Unresolved("unrecognized question"))

    def _legal(self, fld: Field, ctx: JobContext, q: str) -> Optional[Answer]:
        """Eligibility questions whose answer follows from confirmed facts (never EEO, criminal or attestations)."""
        if not self.legal or not LEGAL_AI_OK.search(q) or LEGAL_AI_NEVER.search(q):
            return None
        v = self.legal(fld, ctx, self.p)
        if v in (None, "", []):
            return None
        out = self._fit(fld, Answer(v, "ai_from_confirmed_facts"))
        return out if isinstance(out, Answer) else None

    def _saved(self, q: str, fld: Field):
        """Saved answer for this question, also when another employer words it slightly differently."""
        sa = self.p.saved_answers
        if q in sa:
            return sa[q]
        if len(q) < 25:
            return None  # short labels ("title", "start date") are too ambiguous to fuzzy-match
        import difflib
        best, score = None, 0.0
        for k, v in sa.items():
            r = difflib.SequenceMatcher(None, q, k).ratio()
            if r > score:
                best, score = v, r
        if score >= 0.9 and (not fld.options or choose_option(fld.options, best)):
            return best
        return None

    @staticmethod
    def _is_open_prose(q: str) -> bool:
        return bool(re.search(r"why|tell us|describe|interest|motivat|cover letter|about (yourself|you)|"
                              r"anything else|additional information|what (excites|draws)", q))

    def _optional(self, fld: Field, res: Unresolved) -> Answer | Unresolved:
        return Answer(None, "skip") if not fld.required else res

    def _fit(self, fld: Field, ans: Answer) -> Answer | Unresolved:
        """Convert a canonical value into something the widget accepts."""
        v = ans.value
        if v is None:
            return ans if not fld.required else Unresolved("no value")
        if fld.type == "combobox" and isinstance(v, list):
            return Answer(v, ans.source, ans.sensitive)
        if fld.type in ("select", "radio", "combobox") and fld.options:
            opt = choose_option(fld.options, v)
            if not opt and isinstance(v, str) and str(v) == "United States":
                for alias in ("United States of America", "USA", "US", "U.S.", "America"):
                    opt = choose_option(fld.options, alias)
                    if opt:
                        break
            if not opt and isinstance(v, str) and re.fullmatch(r"[A-Z]{2}", v.strip()):
                from ..apply.worker import US_STATES  # "NJ" -> "New Jersey"
                full = US_STATES.get(v.strip().upper())
                opt = choose_option(fld.options, full) if full else None
            if not opt and re.search(r"phone|country code|dial", fld.label, re.I) and "+1" in str(v):
                opt = next((o for o in fld.options if re.search(r"\+\s?1\b", o) and
                            re.search(r"united states|\bus\b|usa|\bu\.s", o, re.I)), None) or \
                    next((o for o in fld.options if re.search(r"^\s*\+\s?1\s*$|united states", o, re.I)), None)
            if not opt and fld.type == "combobox" and len(fld.options) >= 15 and isinstance(v, str):
                # long searchable list (schools, cities): only the first page was captured; type to search
                return Answer(v, ans.source, ans.sensitive)
            if not opt and isinstance(v, bool):
                # yes/no meaning, worded options: "I understand", "Acknowledged", "No, I decline"...
                rx = (r"^\s*(yes|y)\b|i (understand|acknowledge|agree|accept|confirm|consent)|acknowledg|"
                      r"\bagree\b|understood|\bconfirm|\bi have read|^\s*ok(ay)?\b|^\s*opt.?in\b") if v else \
                     r"^\s*(no|n)\b|decline|do not|don't|disagree|^\s*opt.?out\b"
                opt = next((o for o in fld.options if re.search(rx, o, re.I)), None)
                if not opt and v and len(fld.options) == 1:
                    opt = fld.options[0]  # a single option to tick is the acknowledgement itself
            if not opt:
                return self._optional(fld, Unresolved(f"no option matches '{v}'"))
            return Answer(opt, ans.source, ans.sensitive)
        if fld.type == "checkbox":
            if isinstance(v, bool):
                return Answer(v, ans.source, ans.sensitive)
            if YES.search(str(v)):
                return Answer(True, ans.source, ans.sensitive)
            return Answer(None, "skip") if not fld.required else Unresolved("checkbox meaning unclear")
        if fld.type == "checkbox_group" and fld.options:
            if isinstance(v, list):
                return Answer([o for o in v if o in fld.options], ans.source, ans.sensitive)
            opt = choose_option(fld.options, v)
            return Answer([opt], ans.source, ans.sensitive) if opt else self._optional(fld, Unresolved("no option fits"))
        if isinstance(v, bool):
            return Answer("Yes" if v else "No", ans.source, ans.sensitive)
        return Answer(str(v), ans.source, ans.sensitive)
