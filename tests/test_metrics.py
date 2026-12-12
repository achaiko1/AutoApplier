"""Per-platform numbers and the 4/8/16 browser-count test."""
from datetime import timedelta


def _setup(profile):
    from job_agent.config import ConfigStore
    from job_agent.db import DB
    from job_agent.pipeline import Pipeline
    store = ConfigStore()
    store.save_profile(profile)
    s = store.settings()
    s.rate_limits.parallel_workers = 16
    s.rate_limits.adaptive_workers = True
    store.save_settings(s)
    db = DB()
    return Pipeline(store=store, db=db), db


def _attempt(db, i, ats, status, reason="", start=None, minutes=4):
    from job_agent.db import iso
    from job_agent.models import utcnow
    t0 = start or utcnow() - timedelta(minutes=30)
    db.x("INSERT INTO jobs(company, title, status, first_seen_at, updated_at, last_seen_at, url, source, source_job_id, ats) "
         "VALUES(?,?,?,?,?,?,'https://x','t',?,?)", (f"M{i}", "SWE", status, iso(t0), iso(t0), iso(t0), f"m{i}", ats))
    jid = db.one("SELECT max(id) FROM jobs")[0]
    db.x("INSERT INTO attempts(job_id, mode, started_at, finished_at, status, reason) VALUES(?,?,?,?,?,?)",
         (jid, "live", iso(t0), iso(t0 + timedelta(minutes=minutes)), status, reason))


def test_platform_metrics(profile):
    from job_agent.metrics import count, format_table, platform_metrics
    p, db = _setup(profile)
    for i in range(3):
        _attempt(db, i, "greenhouse", "SUBMITTED_CONFIRMED")
    _attempt(db, 9, "ashby", "BLOCKED", "CAPTCHA challenge after submit")
    count(db, "greenhouse", "duplicates_prevented", 2)
    m = platform_metrics(db, 24, 16)
    gh, ash = m["platforms"]["greenhouse"], m["platforms"]["ashby"]
    assert gh["sent"] == 3 and gh["avg_minutes"] == 4.0 and gh["duplicates_prevented"] == 2
    assert ash["captcha"] == 1 and ash["captcha_rate"] == 1.0
    assert m["total"]["sent"] == 3 and 0 < m["total"]["browser_utilization"] < 1
    assert "greenhouse" in format_table(m)


def test_browser_count_test_picks_best(profile):
    from job_agent.db import iso
    from job_agent.models import utcnow
    p, db = _setup(profile)
    assert p.worker_target() == 4  # the test starts with 4
    st = db.get_state("worker_bench")
    assert st["current"] == 4
    now = utcnow()
    start = now - timedelta(minutes=61)
    db.set_state("worker_bench", {"current": 16, "since": iso(start), "results": {
        "4": {"tries": 5, "sent": 3, "captcha": 0, "sent_per_hour": 3.0},
        "8": {"tries": 12, "sent": 9, "captcha": 1, "sent_per_hour": 9.0}}})
    for i in range(6):
        _attempt(db, 500 + i, "greenhouse", "SUBMITTED_CONFIRMED", start=start + timedelta(minutes=5))
    assert p._bench_step(16) == 8
    b = db.get_state("worker_bench")
    assert b["chosen"] == 8 and b["results"]["16"]["sent"] == 6


def test_parked_workers_open_no_browser(profile, monkeypatch):
    import job_agent.apply.worker as wmod
    import job_agent.pipeline as pmod
    p, db = _setup(profile)
    opened = []

    class W:
        def __init__(self, *a, **k):
            self.workday_review_first = 0

        def __enter__(self):
            opened.append(1)
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(wmod, "BrowserWorker", W)
    monkeypatch.setattr(pmod.time, "sleep", lambda s: None)
    left = {"n": 30}

    def keep():
        left["n"] -= 1
        return left["n"] > 0

    out = p.run_applications(20, live=False, keep_going=keep)
    assert out["workers"] == 16 and not opened  # 4 allowed by the test, none needed: no browser at all
