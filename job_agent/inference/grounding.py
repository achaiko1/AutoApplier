"""Checks a locally written free-text answer against the prompt it came from, so the local model can't add
qualifications the candidate doesn't have. Any doubt sends the question to the cloud model instead
(whose answers go through the app's existing checks, as before).

Rejected when the answer has
  * a technology term that is not in the candidate's facts (naming the posting's stack as a skill is fabrication)
  * a number that appears nowhere in the prompt (invented metrics, years, GPAs)
  * a mid-sentence capitalized name that appears nowhere in the prompt (invented employers, schools, products)
"""
from __future__ import annotations

import re
from typing import Optional

COMMON = {"I", "I'm", "I've", "I'd", "I'll", "My", "The", "This", "That", "These", "In", "At", "As", "On", "For",
          "With", "And", "But", "Dear", "Hiring", "Team", "Sincerely", "Best", "Regards", "Thank", "Thanks", "Yes",
          "No", "None", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "January", "February", "March",
          "April", "May", "June", "July", "August", "September", "October", "November", "December", "English",
          "U.S.", "US", "USA", "United", "States", "America", "American", "Bachelor", "Master", "Science", "Computer",
          "Engineering", "Software", "Engineer", "University", "College", "Fall", "Spring", "Summer", "Winter"}


def _section(prompt: str, tag: str) -> str:
    m = re.search(rf"<{tag}>(.*?)</{tag}>", prompt, re.S)
    return m.group(1) if m else ""


def issue(answer: str, prompt: str) -> Optional[str]:
    """None when the answer stays inside the facts, else why not."""
    from ..profile.tailor import NUM, _tech_terms
    facts = _section(prompt, "candidate_facts") or _section(prompt, "confirmed_facts")
    if not facts:
        return None  # nothing to check against (not a candidate-facts prompt)
    new_tech = _tech_terms(answer) - _tech_terms(facts)
    if new_tech:
        return f"technology not in the candidate's facts: {sorted(new_tech)[:5]}"
    src_nums = set(NUM.findall(prompt))
    new_nums = [n for n in NUM.findall(answer) if n not in src_nums]
    if new_nums:
        return f"numbers not in the facts: {new_nums[:5]}"
    low = prompt.lower()
    for m in re.finditer(r"\b[A-Z][A-Za-z0-9&.+-]{1,}\b", answer):
        w = m.group(0).rstrip(".")
        before = answer[:m.start()].rstrip()
        if not before or before[-1] in ".!?:\n\"'(" or w in COMMON or w.lower() in low:
            continue
        singular = re.sub(r"(?<=[A-Za-z])(es|s)$", "", w)  # "PDFs" when the facts say "PDF"
        if singular != w and (singular in COMMON or singular.lower() in low or w[:-1].lower() in low):
            continue
        return f"name not in the facts or posting: {w}"
    return None
