"""Last check on a typed answer before it goes into a form, whatever produced it (a rule, a saved profile
value, the AI): it must be the kind of answer the question asks for, and an open question must get a real
answer that covers every part of it. Deterministic, no AI call."""
from __future__ import annotations

import re
from typing import Optional

OPEN = re.compile(r"(?<![-\w])(describe\b|explain|tell us|tell me|walk (us|me) through|give (us )?an example|elaborate|briefly|"
                  r"share (what|how|why|an example|more|your thoughts|details|a time|something)|"
                  r"why\b|how (did|do|would|have|will) you (approach|handle|solve|build|design|decide|use|work|deal|"
                  r"manage|go about|prioriti|stay|keep)|"
                  r"what (was|is|are|were|would|did) (the|your|a|an|one|some) .{0,40}(experience|project|approach|"
                  r"challenge|accomplish|achievement|reason|motivat|example|interest|proud|biggest|hardest|"
                  r"most (meaningful|challenging|interesting|difficult|impactful|significant|substantial))|"
                  r"which .{0,60}\b(have you|did you) (built|used|worked|led|shipped|developed|created|deployed))", re.I)
WHERE_Q = re.compile(r"^\s*(from )?(where|what (city|address|location|state|country|timezone|time zone)|which "
                     r"(city|location|office|state|country|timezone))\b|\b(what|which) (is the )?(address|city|location)"
                     r" (from which|where)", re.I)
LINK_Q = re.compile(r"\b(urls?|links?|website|web site|github|linkedin|portfolio|profile|handle|username|repo)\b", re.I)
YESNO_Q = re.compile(r"^\s*(can|could|are|will|would|do|does|have|has|is|did|were|may) (you|we)\b", re.I)
YESNO_A = re.compile(r"^\W*(yes|no|y|n|i (can|am|will|would|do|have|could|cannot|can't|am not|won't|don't|haven't)|"
                     r"absolutely|definitely|sure|correct|not (yet|currently|at this time)|open to|happy to)\b", re.I)
NONE_A = re.compile(r"^\W*(none|n/?a|null|nil|nothing|no answer|not applicable|-+)\W*$", re.I)
URL = re.compile(r"https?://\S+|www\.\S+")
_STOP = set("a an and are as at be by can do does for from have how i if in is it its me my of on or our so that the "
            "their them this to us was we what when where which who why will with would you your yourself any some "
            "please briefly describe explain tell share then also each one most more".split())


def _words(t: str) -> set[str]:
    return {w[:5] for w in re.findall(r"[a-z][a-z0-9+#]+", (t or "").lower()) if w not in _STOP and len(w) > 2}


def parts(question: str) -> list[str]:
    """The separate asks inside one question ('Which X ...? -> then describe Y and Z')."""
    q = re.sub(r"\s+", " ", question or "")
    bits = re.split(r"\s*(?:→|->|\?\s+|;\s+|\.\s+(?=[A-Z])|,? then |,? and then |\balso\b)\s*", q)
    return [b for b in bits if len(_words(b)) >= 2 and not INSTRUCTION.search(b)]


# Form instructions inside a question, not things to answer ("3-5 sentences is plenty", "If you answered No, enter
# N/A", "If yes, please describe": only applies to a Yes)
INSTRUCTION = re.compile(r"^\W*(\d+\s*(?:[-–—]|to)\s*\d+\s+sentences|(in )?(one|two|three|\d+) (or \w+ )?sentences|"
                         r"please (answer|keep|respond|limit|be brief)|keep it (short|brief)|answer briefly|"
                         r"if (yes|so|no|not|applicable|you answered|you selected|none)\b|otherwise\b|select all|"
                         r"we (love|value|appreciate)|ai[- ]assisted|no more than|max(imum)? (of )?\d+|"
                         r"(\d+ )?(words|characters) (max|or less|or fewer)|optional\b)", re.I)


FACT_Q = re.compile(r"\b(salary|compensation|pay|expectations?|how many|years|date|when|start|notice|gpa|"
                    r"phone|email|address|zip|postal|name|title|employer|school|degree|major|graduat)\b", re.I)


def is_open(label: str, ftype: str, strict: bool = False) -> bool:
    """An open question that needs a written answer. ``strict`` (rule and profile answers): only clear wording
    ('describe', 'why', 'tell us') counts, never a yes/no question with an 'if so, explain' tail."""
    lab = label or ""
    if LINK_Q.search(lab) and not re.search(r"describe|explain|tell us|why|walk (us|me)", lab, re.I):
        return False  # "share links to your projects": links are the answer
    yesno = YESNO_Q.search(lab) or re.match(r"(?i)\s*(do|does|is|are) your\b", lab)
    if OPEN.search(lab):
        return not (strict and yesno)
    return (not strict and ftype == "textarea" and len(lab.split()) >= 6 and not yesno and not FACT_Q.search(lab))


PLACE_SRC = re.compile(r"city|location|address|state|postal|country", re.I)


def problem(label: str, ftype: str, value, options: Optional[list] = None, source: str = "") -> Optional[str]:
    """Why this typed answer should not be sent, or None when it is fine."""
    if options or not isinstance(value, str) or ftype not in ("text", "textarea", ""):
        return None
    v = value.strip()
    if not v:
        return None
    if WHERE_Q.search(label or "") and re.fullmatch(r"\W*(yes|no|true|false)\W*", v, re.I):
        return "a 'where' question got yes/no as its answer"
    if NONE_A.match(v) and (is_open(label, ftype) or YESNO_Q.search(label or "")):
        return "the answer is empty ('None')"
    if YESNO_Q.search(label or "") and not OPEN.search(label or ""):
        if not YESNO_A.search(v) and PLACE_SRC.search(source or "") and not re.search(
                r"\b(where|which|what) (city|location|state|country|office)", label or "", re.I):
            return "a yes/no question got a place as its answer"
        return None
    if not is_open(label, ftype, strict=source not in ("generated", "ai_choice")):
        return None
    from .quality import disclaimers
    honest_no = bool(YESNO_Q.search(label or "") and re.match(r"\W*no\b", v, re.I))  # "Have you used Shopify?" "No, ..."
    if source in ("generated", "ai_choice") and disclaimers(v) and not honest_no:
        return "the answer undercuts the candidate with a disclaimer: " + ", ".join(disclaimers(v)[:3])
    if URL.sub("", v).strip(" ,;\n") == "":
        return "an open question got only links"
    if len(v.split()) < (8 if ftype == "textarea" or re.search(r"describe|explain|tell us|walk", label or "", re.I)
                         else 4):
        return "too short for an open question"
    a = _words(v)
    ps = parts(label)
    missed = [p for p in ps if not (_words(p) & a)]
    # AI-written answers must cover every part; a rule's fixed answer must at least speak to the question.
    # Form instructions ("3-5 sentences", "if yes, describe") are not parts (2026-12-15).
    if len(ps) >= 2 and missed and (source == "generated" or len(missed) == len(ps)):
        return "does not answer every part of the question: " + " / ".join(m[:60] for m in missed)
    return None
