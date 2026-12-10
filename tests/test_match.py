"""Resume match scoring, targeting insights plumbing and interview history."""
import json

from job_agent.qualify.match import job_asks, parse_deep, quick_match, resume_evidence, term_lift

LOW_LATENCY = ("New grad Software Engineer building low-latency C++ market data handlers on Linux. "
               "Requirements: C++, multithreading, TCP networking. Nice to have: Python.")
FRONTEND = "Frontend Engineer. Requirements: 3+ years React, TypeScript and CSS."


def test_evidence_prefers_experience(profile):
    ev = resume_evidence(profile)
    assert ev.weight["C++"] == 3.0 and "Acme Trading" in ev.lines["C++"]
    assert ev.weight.get("SQL") == 1.0  # skills list only


def test_quick_match_ranks_core_work_above_other_specialties(profile):
    a = quick_match(profile, "Software Engineer, Market Data", LOW_LATENCY, 1.0)
    b = quick_match(profile, "Frontend Engineer", FRONTEND, 1.0)
    assert a.score > 70 > b.score
    assert "C++" in a.strengths_used and "React" in b.missing


def test_preferred_section_counts_less():
    asks = job_asks("Requirements: C++.\nNice to have: Rust.")
    assert asks["C++"] > asks["Rust"]


def test_parse_deep_clamps_and_rejects():
    d = parse_deep(json.dumps({"score": 140, "level": "entry", "archetype": "x", "matches": [], "gaps": [], "why": "y"}))
    assert d["score"] == 100 and d["method"] == "claude"
    assert parse_deep("not json") is None


def test_term_lift():
    top = [{"quick": {"matched": [{"need": "C++"}, {"need": "Python"}]}}] * 4
    rest = [{"quick": {"matched": [{"need": "Python"}]}}] * 4
    assert term_lift(top, rest)[0]["need"] == "C++"


def _job(db, title, desc, status="QUALIFIED"):
    db.x("INSERT INTO jobs(company, title, description, status, first_seen_at, updated_at, last_seen_at, url, source, "
         "source_job_id, score, seniority) VALUES('Acme',?,?,?,'2026-12-01','2026-12-01','2026-12-01','https://x','t',?,80,'entry')",
         (title, desc, status, title))
    return db.one("SELECT max(id) FROM jobs")[0]


def test_match_jobs_without_ai_and_queue_gate(profile, monkeypatch):
    from job_agent.config import ConfigStore
    from job_agent.db import DB
    from job_agent.pipeline import Pipeline
    store = ConfigStore()
    store.save_profile(profile)
    s = store.settings()
    s.llm.backend = "none"
    store.save_settings(s)
    db = DB()
    p = Pipeline(store=store, db=db)
    good = _job(db, "Software Engineer, Market Data", LOW_LATENCY)
    bad = _job(db, "Frontend Engineer", FRONTEND)
    out = p.match_jobs()
    assert out["quick"] == 2 and out["deep"] == 0
    ids = [r["id"] for r in p.queue(10)]
    assert good in ids and bad not in ids  # without Claude: quick score must clear fallback_quick_min


def test_interviews_api(profile):
    from fastapi.testclient import TestClient
    from job_agent.db import DB
    from job_agent.pipeline import Pipeline
    from job_agent.web.app import create_app
    db = DB()
    c = TestClient(create_app(Pipeline(db=db)))
    r = c.post("/api/interviews", json={"company": "Acme", "role": "SWE", "stage": "Technical interview",
                                        "outcome": "Advanced"})
    assert r.status_code == 200
    lst = c.get("/api/interviews").json()["interviews"]
    assert lst[0]["company"] == "Acme"
    assert c.get("/api/matches").status_code == 200
    assert c.delete(f"/api/interviews/{lst[0]['id']}").status_code == 200


def test_yearly_application_cap():
    from job_agent.pipeline import yearly_cap
    assert yearly_cap("Applicants may submit up to three applications per calendar year across all open roles.") == 3
    assert yearly_cap("You may apply up to 2 applications a year") == 2
    assert yearly_cap("We review applications every year.") is None


def test_no_experience_roles_queued_before_one_to_two_years(profile):
    import json as _j
    from job_agent.config import ConfigStore
    from job_agent.db import DB
    from job_agent.pipeline import Pipeline
    store = ConfigStore()
    store.save_profile(profile)
    s = store.settings()
    s.match.enabled = False
    s.match.min_apply = 90
    store.save_settings(s)
    db = DB()
    p = Pipeline(store=store, db=db)
    two = _job(db, "Software Engineer A", LOW_LATENCY)
    none = _job(db, "Software Engineer B", LOW_LATENCY)
    db.x("UPDATE jobs SET match_score=95, score_detail=? WHERE id=?", (_j.dumps({"components": {"min_years": 2}}), two))
    db.x("UPDATE jobs SET match_score=91, score_detail=? WHERE id=?", (_j.dumps({"components": {"min_years": None}}), none))
    ids = [r["id"] for r in p.queue(10)]
    assert ids.index(none) < ids.index(two)  # same phase (90+): no-experience role first
    lower = _job(db, "Software Engineer C", LOW_LATENCY)
    db.x("UPDATE jobs SET match_score=82, score_detail=? WHERE id=?", (_j.dumps({"components": {"min_years": None}}), lower))
    ids = [r["id"] for r in p.queue(10)]
    assert ids.index(two) < ids.index(lower)  # every 90+ role before any 80+ role
    from job_agent.pipeline import current_tier
    assert current_tier(p.queue(10), [90, 80, 75]) == 90
    p._migrate_settings()
    assert store.settings().match.min_apply == 65 and store.settings().match.tiers[0] == 90


def test_interviewed_role_not_sent_again():
    from job_agent.pipeline import interviewed_for
    iv = [{"company": "WorldQuant", "role": "Software Engineer- Trading Systems"},
          {"company": "FlexTrade", "role": "Software Engineer, C++"}]
    assert interviewed_for("WorldQuant", "Software Engineer - Trading Systems ", iv)
    assert interviewed_for("FlexTrade Systems", "C++ Software Engineer", iv)
    assert interviewed_for("WorldQuant", "Execution Developer", iv) is None
    assert interviewed_for("Optiver", "Software Engineer, C++", iv) is None
