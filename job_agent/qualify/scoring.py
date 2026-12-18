"""Qualification: hard gates first, then a 100-point score with a persisted rationale."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Optional

from ..config import Profile, Settings
from ..models import utcnow
from .eligibility import evaluate
from .geo import US_RX, Geocoder, evaluate_location
from .titles import TitleMatcher

SKILL_ALIASES = {"c++": r"c\+\+|cpp", "c#": r"c#|\.net", "javascript": r"javascript|\bjs\b", "typescript": r"typescript|\bts\b",
                 "go": r"\bgo\b|golang", "postgresql": r"postgres", "kubernetes": r"kubernetes|\bk8s\b",
                 "machine learning": r"machine learning|\bml\b", "react": r"react(\.js)?"}


_FOREIGN_TITLE = re.compile(
    r"[(\[\-–,|]\s*(chile|colombia|mexico|brazil|argentina|peru|canada|uk|united kingdom|ireland|germany|france|spain|"
    r"portugal|poland|romania|netherlands|india|philippines|singapore|japan|china|australia|israel|ukraine|serbia|"
    r"costa rica|latam|emea|apac|europe|toronto|vancouver|london|berlin|bangalore|bengaluru|dublin|paris|"
    r"amsterdam|tel aviv|sydney|krakow|warsaw|lisbon|madrid|sao paulo|são paulo|mexico city|bogota|bogotá|"
    r"buenos aires|santiago|manila|tokyo)\b", re.I)


# a location the geocoder could not place, but plainly abroad: German-market gender tags in the title, foreign
# regions and cities in the location (Alpine Eagle, "Karlsruhe, Baden-Württemberg, München, Bavaria", 2026-12-18)
_ABROAD_TAG = re.compile(r"\((m|w|f|d|x)\s*/\s*(m|w|f|d|x)(\s*/\s*(m|w|f|d|x|i))?\)", re.I)
_ABROAD_PLACE = re.compile(
    r"\b(germany|deutschland|bavaria|bayern|baden|w(ü|ue|u)rttemberg|hessen|sachsen|nordrhein|m(ü|ue|u)nchen|munich|"
    r"karlsruhe|hamburg|frankfurt|stuttgart|k(ö|oe|o)ln|cologne|d(ü|ue|u)sseldorf|leipzig|dresden|nuremberg|"
    r"n(ü|ue|u)rnberg|austria|(ö|oe)sterreich|wien|vienna|switzerland|schweiz|z(ü|ue|u)rich|geneva|gen(è|e)ve|basel|"
    r"berlin|uk|united kingdom|england|scotland|london|manchester|edinburgh|ireland|dublin|france|paris|lyon|"
    r"netherlands|amsterdam|rotterdam|belgium|brussels|spain|madrid|barcelona|portugal|lisbon|italy|milan|rome|"
    r"poland|warsaw|krakow|krak(ó|o)w|czech|prague|sweden|stockholm|denmark|copenhagen|norway|oslo|finland|helsinki|"
    r"canada|toronto|vancouver|montreal|india|bangalore|bengaluru|hyderabad|pune|singapore|australia|sydney|"
    r"melbourne|israel|tel aviv|brazil|s(ã|a)o paulo|mexico|argentina|colombia|philippines|japan|tokyo|china)\b",
    re.I)


@dataclass
class Qualification:
    qualified: bool
    score: float
    components: dict
    reasons: list[str] = field(default_factory=list)
    geo_priority: Optional[int] = None
    geo_label: str = ""
    workplace: str = "unknown"
    seniority: str = ""
    recency_tier: int = 9
    match_score: float = 0.0  # resume/skills overlap, 0..100
    family: Optional[str] = None
    area_rank: Optional[int] = None  # where this location sits in the candidate's area order

    def to_dict(self) -> dict:
        return asdict(self)


def skill_overlap(description: str, skills: list[str]) -> tuple[float, list[str]]:
    if not skills or not description:
        return 0.0, []
    d = description.lower()
    hits = []
    for s in skills:
        rx = SKILL_ALIASES.get(s.lower(), r"\b" + re.escape(s.lower()) + r"\b")
        if re.search(rx, d):
            hits.append(s)
    # normalise: matching ~6 of the candidate's skills is a strong match
    return min(1.0, len(hits) / 6), hits


def recency(posted_at: Optional[datetime], settings: Settings) -> tuple[float, int, Optional[float]]:
    """Return (component 0..1, tier index, age_hours). Tier 0 = freshest."""
    if posted_at is None:
        return 0.35, len(settings.freshness.tiers_hours), None
    age_h = (utcnow() - posted_at).total_seconds() / 3600
    pts = [1.0, 0.8, 0.55]
    for i, h in enumerate(settings.freshness.tiers_hours):
        if age_h <= h:
            return pts[min(i, 2)], i, age_h
    if age_h <= settings.freshness.max_age_days * 24:
        return 0.3, len(settings.freshness.tiers_hours), age_h
    return 0.1, len(settings.freshness.tiers_hours) + 1, age_h


def _all_us(places) -> bool:
    # only a US office listing may be read as remote because of the title; a foreign or unknown city stays out
    return bool(places) and all(pl.country == "US" and not pl.remote for pl in places)


_WORLDWIDE = re.compile(
    r"\b(anywhere in the world|work from anywhere|worldwide|globally remote|fully remote globally|any country|"
    r"any time ?zone|from any location|regardless of (your )?location|open to candidates (globally|worldwide|"
    r"in the (us|united states))|(us|u\.s\.|united states)[- ]based candidates|including the (us|u\.s\.|united states))\b",
    re.I)
_USD = re.compile(r"(?<![A-Za-z])(?:US\$|USD\s?\$?|\$)\s?(\d{1,3}(?:[,.]\d{3})+|\d+(?:\.\d+)?)\s?(k|K)?"
                  r"(\s?(?:/|per|an|a)\s?(?:hour|hr|h)\b)?")
FOREIGN_MIN_USD = 50_000


def _usd_pay(*texts: str) -> int:
    """Highest yearly US-dollar figure a posting states (hourly x 2080), 0 when none. "CA$", "A$", "R$"... are
    other currencies and never count."""
    best = 0
    for t in texts:
        for m in _USD.finditer(t or ""):
            v = float(m.group(1).replace(",", "").replace(".", "") if re.search(r"[,.]\d{3}\b", m.group(1))
                      else m.group(1))
            if m.group(2):
                v *= 1000
            if m.group(3):
                v *= 2080
            if v < 1_000_000:
                best = max(best, int(v))
    return best


class Qualifier:
    def __init__(self, settings: Settings, profile: Profile, geocoder: Geocoder):
        self.s = settings
        self.p = profile
        self.geo = geocoder
        self.titles = TitleMatcher(settings.titles.families, settings.titles.exclude_keywords,
                                   settings.titles.extra_include_patterns)

    def _abroad_remote_ok(self, location, workplace_type, description, salary) -> bool:
        places = self.geo.parse(location or "", workplace_type)
        if _WORLDWIDE.search(location or ""):
            pass  # "Remote - Worldwide", "Anywhere"
        elif not places or not all(pl.remote and pl.remote_scope == "unspecified" for pl in places):
            return False  # "Remote - Canada", "Sydney", "Latin America": remote only inside that country or region
        if not _WORLDWIDE.search(f"{location or ''} {description or ''}"):
            return False
        return _usd_pay(salary or "", description or "") >= FOREIGN_MIN_USD

    def qualify(self, *, title: str, description: str, location: str, workplace_type: Optional[str],
                employment_type: Optional[str], posted_at: Optional[datetime],
                live_on_employer_board: bool = False, salary: Optional[str] = None) -> Qualification:
        """live_on_employer_board: the posting was just read from the employer's own job board, so it is
        open now however long ago it was first published (trading firms keep roles open for years)."""
        tm = self.titles.match(title)
        el = evaluate(title, tm, description, employment_type, self.s.seniority, self.p)
        geo = evaluate_location(location, workplace_type, description, self.s.location, self.geo)
        foreign = _FOREIGN_TITLE.search(title or "")
        if geo.excluded and not foreign and re.search(r"\bremote\b", title or "", re.I) and \
                _all_us(self.geo.parse(location or "", workplace_type)):
            # "Software Engineer I - Remote - Nationwide" listed at one office: the title says it is remote
            alt = evaluate_location(f"Remote - United States; {location}", "remote", description,
                                    self.s.location, self.geo)
            if not alt.excluded:
                geo = alt
        if geo.excluded and not foreign and self._abroad_remote_ok(location, workplace_type, description, salary):
            # D, 2026-12-16: a remote role with an employer abroad is fine when it is open to someone living in the
            # US and pays at least $50k USD; remote only inside another country stays out
            us = evaluate_location("Remote - United States", "remote", description, self.s.location, self.geo)
            if not us.excluded:
                geo = us.__class__(us.priority, "Remote (worldwide)", us.score, geo.places, "remote", False, "",
                                   us.rank)
        if not geo.excluded and re.search(r"\b(worldwide|global|globally|anywhere in the world|international)\b",
                                          location or "", re.I) and not US_RX.search(location or "") and \
                _usd_pay(salary or "", description or "") < FOREIGN_MIN_USD:
            # "Worldwide": often an employer abroad, so it needs the same $50k USD as any abroad role
            geo = geo.__class__(None, "outside target areas", 0.0, geo.places, geo.workplace, True,
                                "outside target areas: worldwide role without $50k+ USD pay")
        if foreign and not geo.excluded and not re.search(r"\b(us|usa|united states|u\.s\.|nyc|new york|americas)\b",
                                                          title, re.I):
            # "Junior Software Engineer (Chile)": the title names another country although the location says remote
            geo = geo.__class__(None, "outside target areas", 0.0, geo.places, geo.workplace, True,
                                f"outside target areas: {foreign.group(0)} in the title")
        if not geo.excluded and geo.priority is None and not US_RX.search(location or "") and \
                (_ABROAD_TAG.search(title or "") or _ABROAD_PLACE.search(location or "")):
            geo = geo.__class__(None, "outside target areas", 0.0, geo.places, geo.workplace, True,
                                "outside target areas: " + (location or title or "")[:80])
        rec, tier, age_h = recency(posted_at, self.s)
        if live_on_employer_board and age_h is not None and age_h > self.s.freshness.max_age_days * 24:
            rec = max(rec, 0.5)  # evergreen but open: neither rejected nor ranked as stale
        overlap, hits = skill_overlap(description, self.p.skills)

        reasons = list(el.reasons)
        if geo.excluded:
            reasons.append(geo.reason)
        if age_h is not None and age_h > self.s.freshness.max_age_days * 24 and not self.s.freshness.process_older \
                and not live_on_employer_board:
            reasons.append(f"posted {int(age_h // 24)} days ago")
        if posted_at is None and not self.s.freshness.process_unknown_date:
            reasons.append("posting date unknown")

        role = tm.fit if not self.p.skills else 0.7 * tm.fit + 0.3 * max(overlap, 0.4 if tm.fit else 0)
        w = self.s.weights
        comps = {
            "geography": round(w.geography * geo.score, 2),
            "role_fit": round(w.role_fit * role, 2),
            "seniority": round(w.seniority * el.seniority_score, 2),
            "recency": round(w.recency * rec, 2),
        }
        total = round(sum(comps.values()), 1)
        comps.update({"title_family": tm.family, "skills_matched": hits, "min_years": el.min_years,
                      "age_hours": round(age_h, 1) if age_h is not None else None,
                      "places": [p.label for p in geo.places][:6]})
        qualified = not reasons and total >= self.s.auto_submit_threshold
        if not reasons and total < self.s.auto_submit_threshold:
            reasons.append(f"score {total} below threshold {self.s.auto_submit_threshold}")
        return Qualification(
            qualified=qualified, score=total, components=comps, reasons=reasons, geo_priority=geo.priority,
            geo_label=geo.label, workplace=geo.workplace, seniority=el.seniority_label, recency_tier=tier,
            match_score=round(100 * (0.6 * tm.fit + 0.4 * overlap), 1) if self.p.skills else round(100 * tm.fit, 1),
            family=tm.family, area_rank=geo.rank)
