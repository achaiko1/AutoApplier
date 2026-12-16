"""Location parsing, geocoding and region matching (point-in-polygon / radius).

Regions are user-defined (drawn on the dashboard map). Nothing here assumes NYC.
"""
from __future__ import annotations

import json
import math
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from shapely.geometry import Point, Polygon

from ..config import LocationSettings, Region

_GAZ = json.loads((Path(__file__).resolve().parent.parent / "data" / "gazetteer.json").read_text(encoding="utf-8"))
PLACES: dict[str, list[float]] = _GAZ["places"]
ALIASES: dict[str, str] = _GAZ["aliases"]
STATES: dict[str, str] = _GAZ["states"]
STATE_BY_NAME = {v.lower(): k for k, v in STATES.items()}
NON_US = set(_GAZ["non_us"])
NON_US_COUNTRIES = {"canada", "united kingdom", "uk", "england", "ireland", "germany", "france", "netherlands", "spain",
                    "portugal", "italy", "switzerland", "india", "singapore", "japan", "china", "hong kong", "australia",
                    "brazil", "mexico", "israel", "poland", "sweden", "denmark", "belgium", "austria", "romania",
                    "serbia", "ukraine", "korea", "south korea", "taiwan", "philippines", "argentina", "colombia",
                    "ontario", "british columbia", "quebec", "uae", "united arab emirates", "czech republic"}

REMOTE_RX = re.compile(r"\b(remote|anywhere|work from home|wfh|distributed|telecommute|virtual)\b", re.I)
HYBRID_RX = re.compile(r"\bhybrid\b", re.I)
US_RX = re.compile(r"\b(us|usa|u\.s\.a?\.?|united states|america|north america|us only|us-based|nationwide)\b", re.I)
SPLIT_RX = re.compile(r"\s*(?:;|\||\n|/| or |•| and (?=[A-Z]))\s*")
NOISE_RX = re.compile(r"\((hq|headquarters|office|in[- ]office|on[- ]?site|onsite|hybrid|remote[^)]*)\)|"
                      r"\b(hq|headquarters|office|in[- ]office|on[- ]?site|onsite|hybrid)\b|^\s*-\s*|\s*-\s*$", re.I)


@dataclass
class Place:
    label: str
    lat: Optional[float] = None
    lon: Optional[float] = None
    state: Optional[str] = None
    country: str = "US"  # "US", "non-US" or "unknown"
    remote: bool = False
    remote_scope: str = ""  # "us" | "non-us" | "states:NY,NJ" | "unspecified"


@dataclass
class GeoResult:
    priority: Optional[int]  # best (lowest) matching priority, None = outside all regions
    label: str
    score: float  # 0..1 geography component
    places: list[Place] = field(default_factory=list)
    workplace: str = "unknown"  # onsite | hybrid | remote | unknown
    excluded: bool = False
    reason: str = ""
    rank: Optional[int] = None  # best area rank (lower = apply first), see Region.rank


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def region_contains(r: Region, lat: float, lon: float) -> bool:
    if r.kind == "circle" and r.center:
        return haversine_km((lat, lon), (r.center[0], r.center[1])) <= r.radius_km
    if r.kind == "polygon" and len(r.coordinates) >= 3:
        # coordinates stored [lat, lon]; shapely uses (x=lon, y=lat)
        return Polygon([(c[1], c[0]) for c in r.coordinates]).buffer(1e-9).contains(Point(lon, lat))
    return False


def _qualifier(tok: str) -> bool:
    """A comma token that qualifies the city before it (state, country) rather than naming a new city."""
    t = tok.strip()
    return t.upper() in STATES or t.lower() in STATE_BY_NAME or bool(US_RX.fullmatch(t)) or \
        t.lower() in NON_US_COUNTRIES


def _is_state(tok: str) -> bool:
    t = tok.strip()
    return t.upper() in STATES or t.lower() in STATE_BY_NAME


def _city_groups(part: str) -> list[str]:
    """'New York, London, Singapore' -> three places; 'Austin, TX, United States' stays one;
    'San Francisco, CA, New York, NY' -> two; 'Chicago, New York' -> two (Chicago isn't in New York state)."""
    toks = [t.strip() for t in part.split(",") if t.strip()]
    groups: list[list[str]] = []
    has_state: list[bool] = []
    for t in toks:
        if groups and _qualifier(t):
            if _is_state(t):
                city = groups[-1][0].lower()
                st = t.upper() if t.upper() in STATES else STATE_BY_NAME[t.lower()]
                known = [k.split("|")[1] for k in PLACES if k.split("|")[0] == city]
                if has_state[-1] or (known and st not in known):
                    groups.append([t])
                    has_state.append(False)
                    continue
                has_state[-1] = True
            groups[-1].append(t)
        else:
            groups.append([t])
            has_state.append(False)
    return [", ".join(g) for g in groups] or [part]


def _workday_style(part: str) -> str:
    """Workday writes 'New York - New York' / 'USA - NJ - Jersey City' / 'NY - New York City': -> 'City, ST'."""
    bits = [b.strip() for b in re.split(r"\s+-\s+", part) if b.strip()]
    if len(bits) < 2:
        return part
    if US_RX.fullmatch(bits[0].lower()) or bits[0].lower() in ("usa", "us", "united states", "united states of america"):
        bits = bits[1:]
    if len(bits) == 2:
        st = bits[0].upper() if bits[0].upper() in STATES else STATE_BY_NAME.get(bits[0].lower())
        if st:
            return f"{bits[1]}, {st}"
    return part


class Geocoder:
    """Offline gazetteer first; optional OSM Nominatim fallback (1 req/s, cached in SQLite)."""

    TIMEOUT = 10.0  # seconds per online lookup (the shared client's 30 s is too long for one location)
    BACKOFF = 600.0  # after a failed/stalled lookup, stay offline this long (shared by every Geocoder)
    _down_until = 0.0

    def __init__(self, db=None, online: bool = False, http=None):
        self.db = db
        self.online = online and http is not None
        self.http = http
        self._lock = threading.Lock()
        self._last = 0.0

    def lookup(self, city: str, state: Optional[str]) -> Optional[tuple[float, float, Optional[str]]]:
        c = re.sub(r"[^a-z .'-]", "", city.lower()).strip()
        c = re.sub(r"\s+", " ", c)
        if c in ALIASES:
            k = ALIASES[c]
            lat, lon = PLACES[k]
            return lat, lon, k.split("|")[1]
        if state and f"{c}|{state}" in PLACES:
            lat, lon = PLACES[f"{c}|{state}"]
            return lat, lon, state
        if not state:
            hits = [k for k in PLACES if k.split("|")[0] == c]
            if len(hits) == 1 or (hits and c == "new york"):
                k = "new york|NY" if c == "new york" else hits[0]
                lat, lon = PLACES[k]
                return lat, lon, k.split("|")[1]
        return self._online(f"{city}, {state}, USA" if state else f"{city}, USA", state)

    def _online(self, query: str, state: Optional[str]) -> Optional[tuple[float, float, Optional[str]]]:
        key = query.lower()
        if self.db is not None:
            r = self.db.one("SELECT lat, lon, label FROM geocache WHERE query=?", (key,))
            if r:
                return (r["lat"], r["lon"], r["label"] or state) if r["lat"] is not None else None
        if not self.online:
            return None
        if Geocoder._down_until > time.monotonic():
            return None  # the geocoder just failed or stalled: don't spend a timeout on every location
        with self._lock:
            wait = self._last + 1.1 - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
        try:
            res = self.http.get_json("https://nominatim.openstreetmap.org/search",
                                     params={"q": query.replace(", USA", ""), "format": "json", "limit": 1,
                                             "addressdetails": 1}, retries=1, timeout=self.TIMEOUT)
            if res and (res[0].get("address") or {}).get("country_code") != "us":
                res = []  # a foreign city: never map it onto a US region
        except Exception:
            Geocoder._down_until = time.monotonic() + self.BACKOFF
            return None
        out = None
        if res:
            st = None
            iso = (res[0].get("address") or {}).get("ISO3166-2-lvl4", "")
            if iso.startswith("US-"):
                st = iso[3:]
            out = (float(res[0]["lat"]), float(res[0]["lon"]), st or state)
        if self.db is not None:
            from ..db import iso as _iso
            from ..models import utcnow
            self.db.x("INSERT OR REPLACE INTO geocache(query,lat,lon,label,created_at) VALUES(?,?,?,?,?)",
                      (key, out[0] if out else None, out[1] if out else None, out[2] if out else None, _iso(utcnow())))
        return out

    # ------------------------------------------------------------------ parsing
    def parse(self, location: str, workplace_type: Optional[str] = None) -> list[Place]:
        places: list[Place] = []
        text = (location or "").strip()
        if not text:
            return places
        if US_RX.fullmatch(re.sub(r"[()]", "", text).strip()):
            # the whole location is the country ("United States", "US", "USA"): anywhere in the US, so it is
            # read as remote within the US, never geocoded to the middle of Kansas (2026-12-16: 100+ such roles
            # were rejected as 'outside target areas', several of them remote in the title)
            return [Place(label=text, remote=True, remote_scope="us", country="US")]
        for part in SPLIT_RX.split(text):
            part = part.strip(" ,-")
            if not part:
                continue
            low = part.lower()
            if REMOTE_RX.search(low):
                scope = "unspecified"
                if any(re.search(r"\b" + re.escape(n) + r"\b", low) for n in NON_US) and not US_RX.search(low):
                    scope = "non-us"
                elif US_RX.search(low):
                    scope = "us"
                else:
                    sts = [s for s in STATES if re.search(r"\b" + s + r"\b", part)] + \
                          [STATE_BY_NAME[n] for n in STATE_BY_NAME if n in low]
                    if sts:
                        scope = "states:" + ",".join(sorted(set(sts)))
                places.append(Place(label=part, remote=True, remote_scope=scope,
                                    country="non-US" if scope == "non-us" else "US"))
                rest = REMOTE_RX.sub("", part).strip(" ,-()")
                if not rest or US_RX.fullmatch(rest.strip()) or len(rest) < 3:
                    continue
                part = rest
                low = part.lower()
            part = NOISE_RX.sub("", part).strip(" ,-")
            if not part:
                continue
            part = _workday_style(part)
            if US_RX.fullmatch(part.strip()) and (workplace_type or "").lower() == "remote":
                places.append(Place(label=part, remote=True, remote_scope="us", country="US"))
                continue
            for group in _city_groups(part):
                p = self._place(group)
                if p:
                    places.append(p)
        return places

    def _place(self, part: str) -> Optional[Place]:
        low = part.lower().strip()
        tokens = [t.strip() for t in part.split(",") if t.strip()]
        if any(re.fullmatch(re.escape(n), t.lower()) for t in tokens for n in NON_US) or \
                (low in NON_US):
            return Place(label=part, country="non-US")
        city, state = tokens[0], None
        for t in tokens[1:]:
            tt = t.strip().upper()
            if tt in STATES:
                state = tt
            elif t.lower() in STATE_BY_NAME:
                state = STATE_BY_NAME[t.lower()]
            elif t.lower() in NON_US:
                return Place(label=part, country="non-US")
        if not state and city.lower() in STATE_BY_NAME and city.lower() not in ("new york", "washington"):
            st = STATE_BY_NAME[city.lower()]
            return Place(label=part, state=st, country="US")  # whole state, no point
        if city.upper() in STATES and len(tokens) == 1:
            return Place(label=part, state=city.upper(), country="US")
        hit = self.lookup(city, state)
        if hit:
            return Place(label=part, lat=hit[0], lon=hit[1], state=hit[2], country="US")
        if state:
            return Place(label=part, state=state, country="US")
        return Place(label=part, country="unknown")


def evaluate_location(location: str, workplace_type: Optional[str], description: str,
                      cfg: LocationSettings, geocoder: Geocoder) -> GeoResult:
    places = geocoder.parse(location, workplace_type)
    wt = (workplace_type or "").lower()
    if not places and description:
        # last resort: look for a remote statement in the description head
        if REMOTE_RX.search(description[:600]) and re.search(r"fully remote|100% remote|remote[- ]first", description, re.I):
            places = [Place(label="Remote (from description)", remote=True, remote_scope="unspecified")]
    workplace = ("remote" if wt == "remote" or (places and all(p.remote for p in places)) else
                 "hybrid" if wt == "hybrid" or HYBRID_RX.search(location or "") else
                 "onsite" if wt in ("onsite", "on-site", "in-office") or any(p.lat for p in places) else "unknown")
    if workplace == "hybrid" and not cfg.accept_hybrid:
        return GeoResult(None, "hybrid not accepted", 0, places, workplace, True, "hybrid disabled")
    if workplace == "onsite" and not cfg.accept_onsite:
        return GeoResult(None, "onsite not accepted", 0, places, workplace, True, "onsite disabled")

    regions = [r for r in cfg.regions if r.enabled]
    best: Optional[tuple[int, float, str]] = None  # (priority, score, label)
    best_rank: Optional[int] = None

    def consider(prio: int, label: str, bonus: float = 0.0, rank: Optional[int] = None) -> None:
        nonlocal best, best_rank
        rk = rank if rank is not None else prio * 10
        best_rank = rk if best_rank is None else min(best_rank, rk)
        pts = min(1.0, cfg.priority_points.get(prio, 0.3) + bonus)
        if best is None or prio < best[0] or (prio == best[0] and pts > best[1]):
            best = (prio, pts, label)

    for p in places:
        if p.remote:
            rp = cfg.remote
            if not rp.enabled:
                continue
            ok = (p.remote_scope == "us" and rp.accept_us_wide) or \
                 (p.remote_scope.startswith("states:") and
                  set(p.remote_scope[7:].split(",")) & set(rp.accepted_states)) or \
                 (p.remote_scope == "unspecified" and rp.accept_us_wide)
            if p.remote_scope == "non-us" and rp.reject_non_us_only:
                ok = False
            if ok:
                consider(rp.priority, f"Remote ({p.remote_scope})", 0.0, rp.rank)
            continue
        if p.lat is None:
            # state-level match: regions flagged with a state name in their id/name (e.g. "state:NJ")
            for r in regions:
                if r.mode == "include" and p.state and r.id.lower() == f"state:{p.state.lower()}":
                    consider(r.priority, r.name, r.bonus, r.rank)
            continue
        if any(r.mode == "exclude" and region_contains(r, p.lat, p.lon) for r in regions):
            continue
        for r in regions:
            if r.mode == "include" and region_contains(r, p.lat, p.lon):
                consider(r.priority, r.name, r.bonus, r.rank)

    if best:
        return GeoResult(best[0], best[2], best[1], places, workplace, rank=best_rank)
    if not places or all(p.country == "unknown" or (p.lat is None and not p.remote and p.country == "US")
                         for p in places):
        return GeoResult(None, "unknown location", 0.1, places, workplace, False, "location unknown")
    return GeoResult(None, "outside target areas", 0.0, places, workplace, True,
                     "outside target areas: " + (location or "")[:80])
