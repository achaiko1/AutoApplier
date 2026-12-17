from datetime import timedelta
"""At most N items a day are handed to the candidate; the rest wait, best first (2026-12-11)."""
from tests.test_parallel import _job, _setup


def _pipe(profile, monkeypatch, apply, mx=3):
    p, db = _setup(profile, monkeypatch, apply, workers=2)
    s = p.store.settings()
    s.attention_daily_max = mx
    s.rate_limits.per_host_min_seconds = 0
    p.store.save_settings(s)
    for k in ("attention_1211", "attention_off_1211", "browsers_16"):
        db.set_state(k, True)
    return p, db


def test_questions_over_allowance_are_parked_then_released(profile, monkeypatch):
    from job_agent.apply.worker import ApplyResult
    from job_agent.models import JobStatus
    p, db = _pipe(profile, monkeypatch, lambda **k: ApplyResult(JobStatus.NEEDS_REVIEW, "1 unresolved required question(s)"))
    for i in range(5):
        _job(db, f"Co{i}")
    p.run_applications(20, live=True)
    st = dict(db.q("SELECT status, count(*) FROM jobs GROUP BY status"))
    assert st == {"NEEDS_REVIEW": 3, "PARKED": 2}
    assert p.release_parked() == 0  # today's allowance is used
    db.set_state("attention_day", {"day": "2000-01-01", "n": 9})  # a new day
    assert p.release_parked() == 2
    assert db.one("SELECT count(*) FROM jobs WHERE status='NEEDS_REVIEW'")[0] == 5


def test_bot_check_retried_later_not_shown(profile, monkeypatch):
    from job_agent.apply.worker import ApplyResult
    from job_agent.models import JobStatus
    p, db = _pipe(profile, monkeypatch, lambda **k: ApplyResult(JobStatus.BLOCKED, "CAPTCHA shown before submit"))
    j = _job(db, "Co", ats="ashby")
    p.run_applications(5, live=True)
    r = db.job(j)
    assert r["status"] == "QUALIFIED" and r["not_before"] and p.attention_used() == 0
    assert all(x["id"] != j for x in p.queue(50))  # waits until its retry time
    db.x("UPDATE jobs SET not_before='2000-01-01' WHERE id=?", (j,))
    db.x("UPDATE attempts SET started_at='2000-01-01T00:00:00+00:00'")  # the company's day of rest is over
    p._wall_cache = None
    p.run_applications(5, live=True)
    r = db.job(j)  # second check: not sent, kept off the candidate's list, retried when the site opens up
    assert r["status"] == "SKIPPED" and "CAPTCHA" in r["blocker"] and p.attention_used() == 0


def test_transient_fill_error_retried_once(profile, monkeypatch):
    from job_agent.apply.worker import ApplyResult
    from job_agent.models import JobStatus
    p, db = _pipe(profile, monkeypatch, lambda **k: ApplyResult(JobStatus.NEEDS_REVIEW, "could not fill 'Location'"))
    j = _job(db, "Co")
    p.run_applications(5, live=True)
    assert db.job(j)["status"] == "QUALIFIED" and db.job(j)["not_before"]


def test_existing_pile_trimmed_to_allowance(profile, monkeypatch):
    p, db = _pipe(profile, monkeypatch, lambda **k: None, mx=2)
    ids = [_job(db, f"Co{i}") for i in range(5)]
    for i in ids:
        db.x("UPDATE jobs SET status='NEEDS_REVIEW', attempts=1 WHERE id=?", (i,))
    out = p.park_over_allowance()
    assert out["kept"] == 2 and out["parked"] == 3
    assert p.requeue_reviews() == 5  # answering questions retries parked ones too


def test_paused_site_does_not_stall_others(profile, monkeypatch):
    from job_agent.apply.worker import ApplyResult
    from job_agent.db import iso
    from job_agent.models import JobStatus, utcnow
    p, db = _pipe(profile, monkeypatch, lambda **k: ApplyResult(JobStatus.SUBMITTED_CONFIRMED, "ok"), mx=1)
    monkeypatch.setattr(type(p), "PER_COMPANY_CAPTCHA", ())
    db.set_state("attention_day", {"day": p._day(), "n": 1})  # today's allowance used
    for k in range(6):  # six different jobs, each blocked on its first try
        old = _job(db, f"Old{k}", ats="ashby")
        db.x("UPDATE jobs SET status='BLOCKED' WHERE id=?", (old,))
        db.x("INSERT INTO attempts(job_id,mode,started_at,status,reason) VALUES(?,?,?,?,?)",
             (old, "live", iso(utcnow()), "BLOCKED", "CAPTCHA shown before submit"))
    for i in range(30):
        _job(db, f"A{i}", ats="ashby")
    gh = [_job(db, f"G{i}") for i in range(3)]
    out = p.run_applications(50, live=True)
    assert all(db.job(g)["status"] == "SUBMITTED_CONFIRMED" for g in gh)
    assert db.one("SELECT count(*) FROM jobs WHERE ats='ashby' AND status='QUALIFIED'")[0] == 30


def test_claim_blocks_same_posting_twice(profile, monkeypatch):
    p, db = _pipe(profile, monkeypatch, lambda **k: None)
    a = _job(db, "Acme")
    b = db.x("INSERT INTO jobs(company, title, status, first_seen_at, updated_at, last_seen_at, url, source, source_job_id, "
             "score, ats) VALUES('acme','Software Engineer','QUALIFIED','x','x','x','https://y','other','z',80,'lever')")
    ja, jb = db.job(a), db.job(b)
    assert db.claim(ja, "w1")
    assert not db.claim(jb, "w2")  # same company and title from another board
    assert db.claim(ja, "w1")  # re-claiming your own is fine
    db.release(a)
    assert db.claim(jb, "w2")


def test_legal_ai_only_for_eligibility(profile):
    from job_agent.profile.answers import AnswerEngine, Field, JobContext
    seen = []

    def legal(fld, ctx, p):
        seen.append(fld.label)
        return "Not applicable"
    eng = AnswerEngine(profile, legal=legal)
    ctx = JobContext(company="X", title="SWE", location="New York, NY", description="")
    r = eng.resolve(Field(key="a", label="Do you hold a work permit for Canada?", type="select", required=True,
                          options=["Yes", "No", "Not applicable"]), ctx)
    assert r.value == "Not applicable"
    eng.resolve(Field(key="b", label="Have you ever been convicted of a felony?", type="select", required=True,
                      options=["Yes", "No"]), ctx)
    assert all("felony" not in s for s in seen)


def test_capped_companies_leave_the_queue(profile, monkeypatch):
    from job_agent.db import iso
    from job_agent.models import utcnow
    p, db = _pipe(profile, monkeypatch, lambda **k: None)
    for i in range(3):
        j = _job(db, f"Busy{i}")
        db.x("UPDATE jobs SET company='Busy', status='SUBMITTED_CONFIRMED', applied_at=? WHERE id=?", (iso(utcnow()), j))
    k = _job(db, "Busy3")
    db.x("UPDATE jobs SET company='Busy' WHERE id=?", (k,))
    free = _job(db, "Free")
    assert [r["id"] for r in p.queue(10)] == [free]


def test_bot_check_burst_rests_that_site(profile, monkeypatch):
    from job_agent.config import ConfigStore
    from job_agent.db import DB, iso
    from job_agent.models import utcnow
    from job_agent.pipeline import Pipeline

    store = ConfigStore()
    store.save_profile(profile)
    db = DB()
    p = Pipeline(store=store, db=db)
    monkeypatch.setattr(Pipeline, "PER_COMPANY_CAPTCHA", ())  # site-wide behaviour (per-company walls: own test)
    now = iso(utcnow())
    for i, (ats, st, why) in enumerate([("ashby", "BLOCKED", "CAPTCHA challenge after submit")] * 5 +
                                       [("greenhouse", "SUBMITTED_CONFIRMED", "")] * 3 +
                                       [("greenhouse", "BLOCKED", "CAPTCHA challenge after submit")]):
        db.x("INSERT INTO jobs(company, title, status, first_seen_at, updated_at, last_seen_at, url, source, source_job_id, ats) "
             "VALUES(?,?,'QUALIFIED',?,?,?,'https://x','t',?,?)", (f"C{i}", "SWE", now, now, now, f"b{i}", ats))
        jid = db.one("SELECT max(id) FROM jobs")[0]
        db.x("INSERT INTO attempts(job_id, mode, started_at, finished_at, status, reason) VALUES(?,?,?,?,?,?)",
             (jid, "live", now, now, st, why))
    assert p.bot_check_burst_ats() == {"ashby"}


def test_finish_list_page(profile):
    from job_agent.__main__ import finish_list
    from job_agent.config import ConfigStore
    from job_agent.db import DB, iso
    from job_agent.models import utcnow
    from job_agent.pipeline import Pipeline

    store = ConfigStore()
    store.save_profile(profile)
    db = DB()
    pl = Pipeline(store=store, db=db)  # start-up migrations run first
    now = iso(utcnow())
    db.x("INSERT INTO jobs(company, title, status, blocker, first_seen_at, updated_at, last_seen_at, url, source, source_job_id, ats) "
         "VALUES('Acme','SWE','BLOCKED','CAPTCHA challenge after submit',?,?,?,'https://jobs.ashbyhq.com/acme/1','t','f1','ashby')",
         (now, now, now))
    page = finish_list(pl).read_text(encoding="utf-8")
    assert "Acme" in page and "https://jobs.ashbyhq.com/acme/1" in page


def test_walled_site_skipped_with_occasional_probe(profile, monkeypatch):
    from datetime import timedelta
    from job_agent.config import ConfigStore
    from job_agent.db import DB, iso
    from job_agent.models import utcnow
    from job_agent.pipeline import Pipeline

    store = ConfigStore()
    store.save_profile(profile)
    db = DB()
    p = Pipeline(store=store, db=db)
    monkeypatch.setattr(Pipeline, "PER_COMPANY_CAPTCHA", ())  # site-wide behaviour (per-company walls: own test)

    def add(i, when):
        t = iso(when)
        db.x("INSERT INTO jobs(company, title, status, first_seen_at, updated_at, last_seen_at, url, source, source_job_id, ats) "
             "VALUES(?,?,'BLOCKED',?,?,?,'https://x','t',?,'ashby')", (f"W{i}", "SWE", t, t, t, f"w{i}"))
        jid = db.one("SELECT max(id) FROM jobs")[0]
        db.x("INSERT INTO attempts(job_id, mode, started_at, finished_at, status, reason) VALUES(?,?,?,?,?,?)",
             (jid, "live", t, t, "BLOCKED", "CAPTCHA challenge after submit"))

    for i in range(6):
        add(i, utcnow() - timedelta(hours=5))
    assert p.walled_ats() == set()  # nothing tried for 3+ hours: one test try is allowed
    add(9, utcnow())
    assert p.walled_ats() == {"ashby"}


def test_site_erroring_for_everyone_rests(profile):
    from job_agent.config import ConfigStore
    from job_agent.db import DB, iso
    from job_agent.models import utcnow
    from job_agent.pipeline import Pipeline

    store = ConfigStore()
    store.save_profile(profile)
    db = DB()
    p = Pipeline(store=store, db=db)
    now = iso(utcnow())
    for i in range(5):
        db.x("INSERT INTO jobs(company, title, status, first_seen_at, updated_at, last_seen_at, url, source, source_job_id, ats) "
             "VALUES(?,?,'QUALIFIED',?,?,?,'https://x','t',?,'lever')", (f"E{i}", "SWE", now, now, now, f"e{i}"))
        jid = db.one("SELECT max(id) FROM jobs")[0]
        db.x("INSERT INTO attempts(job_id, mode, started_at, finished_at, status, reason) VALUES(?,?,?,?,?,?)",
             (jid, "live", now, now, "FAILED_RETRYABLE", "TimeoutError: application took over 12 minutes"))
    assert "lever" in p.bot_check_burst_ats()
    assert p.worker_target() == p.settings.rate_limits.parallel_workers  # no browser-count test by default


def test_captcha_walls_are_per_company(profile, monkeypatch):
    """A company whose form always shows a CAPTCHA leaves the queue; the rest of the site keeps going."""
    from job_agent.config import ConfigStore
    from job_agent.db import DB, iso
    from job_agent.models import utcnow
    from job_agent.pipeline import Pipeline

    store = ConfigStore()
    store.save_profile(profile)
    db = DB()
    p = Pipeline(store=store, db=db)
    now = iso(utcnow())

    def job(co, status="QUALIFIED"):
        db.x("INSERT INTO jobs(company, ats_company, title, status, first_seen_at, updated_at, last_seen_at, url, source, "
             "source_job_id, ats, score) VALUES(?,?,?,?,?,?,?,'https://x','t',?,'ashby',80)",
             (co, co.lower(), "SWE", status, now, now, now, f"{co}{db.one('SELECT count(*) FROM jobs')[0]}"))
        return db.one("SELECT max(id) FROM jobs")[0]

    def tried(jid, st, why=""):
        db.x("INSERT INTO attempts(job_id, mode, started_at, finished_at, status, reason) VALUES(?,?,?,?,?,?)",
             (jid, "live", now, now, st, why))

    for k in range(3):
        tried(job("Walled", "BLOCKED"), "BLOCKED", "CAPTCHA challenge after submit (not bypassed)")
    for k in range(3):
        tried(job(f"New{k}", "BLOCKED"), "BLOCKED", "CAPTCHA challenge after submit (not bypassed)")
    tried(job("Open", "SUBMITTED_CONFIRMED"), "SUBMITTED_CONFIRMED", "confirmation shown")
    ready = [job("Walled"), job("Open"), job("New0"), job("Fresh")]
    assert ("ashby", "walled") in p.walled_companies()
    assert p.bot_check_burst_ats() == set() and p.bot_check_heavy_ats() == set()
    # one CAPTCHA rests that company for a day (its other jobs are not tried minutes later), then it is back
    assert {r["id"] for r in p.queue(limit=50)} == {ready[1], ready[3]}
    db.x("UPDATE attempts SET started_at=? WHERE reason LIKE '%CAPTCHA%'", (iso(utcnow() - timedelta(hours=25)),))
    p._wall_cache = None
    assert {r["id"] for r in p.queue(limit=50)} == set(ready[1:])
