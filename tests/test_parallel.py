import pytest
"""Parallel application workers: several companies at once, never two applications to one company at once."""
import threading
import time


def test_parallel_workers_one_company_at_a_time(profile, monkeypatch):
    import job_agent.apply.worker as wmod
    from job_agent.apply.worker import ApplyResult
    from job_agent.config import ConfigStore
    from job_agent.db import DB
    from job_agent.models import JobStatus
    from job_agent.pipeline import Pipeline

    active: dict[str, int] = {}
    peak = {"all": 0, "same_co": 0}
    lock = threading.Lock()

    class FakeWorker:
        def __init__(self, *a, **k):
            self.workday_review_first = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def apply(self, *, ctx, live, on_submit_click, **k):
            with lock:
                active[ctx.company] = active.get(ctx.company, 0) + 1
                peak["all"] = max(peak["all"], sum(active.values()))
                peak["same_co"] = max(peak["same_co"], max(active.values()))
            time.sleep(0.05)
            with lock:
                active[ctx.company] -= 1
            return ApplyResult(JobStatus.DRY_RUN_OK, "ok")

    monkeypatch.setattr(wmod, "BrowserWorker", FakeWorker)
    store = ConfigStore()
    store.save_profile(profile)
    s = store.settings()
    s.llm.backend = "none"
    s.tailor_resume = False
    s.rate_limits.parallel_workers = 3
    s.match.enabled = False
    store.save_settings(s)
    db = DB()
    p = Pipeline(store=store, db=db)
    for i in range(9):
        co = ["Acme", "Beta", "Gamma", "Delta"][i % 4]
        db.x("INSERT INTO jobs(company, title, description, status, first_seen_at, updated_at, last_seen_at, url, source, "
             "source_job_id, score, seniority) VALUES(?,?,?,'QUALIFIED','2026-12-01','2026-12-01','2026-12-01','https://x','t',?,80,'entry')",
             (co, f"Software Engineer {i}", "Entry level C++", f"j{i}"))
    out = p.run_applications(20, live=False)
    assert out["attempted"] == 9 and out["workers"] == 3
    assert peak["all"] > 1 and peak["same_co"] == 1


def test_continuous_apply_picks_up_new_jobs(profile, monkeypatch):
    """With keep_going, workers wait for new queue entries instead of stopping."""
    import job_agent.apply.worker as wmod
    import job_agent.pipeline as pmod
    from job_agent.apply.worker import ApplyResult
    from job_agent.config import ConfigStore
    from job_agent.db import DB
    from job_agent.models import JobStatus
    from job_agent.pipeline import Pipeline

    class FakeWorker:
        def __init__(self, *a, **k):
            self.workday_review_first = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def apply(self, **k):
            return ApplyResult(JobStatus.DRY_RUN_OK, "ok")

    monkeypatch.setattr(wmod, "BrowserWorker", FakeWorker)
    store = ConfigStore()
    store.save_profile(profile)
    s = store.settings()
    s.llm.backend = "none"
    s.tailor_resume = False
    s.rate_limits.parallel_workers = 2
    s.match.enabled = False
    store.save_settings(s)
    db = DB()
    p = Pipeline(store=store, db=db)
    # a fresh database re-checks every queued job against the rules on its first qualify pass, which would
    # reject these hand-made jobs (no location) if it happened to run just after add(1)
    db.set_state("rules_version", pmod.RULES_VERSION)

    def add(i):
        db.x("INSERT INTO jobs(company, title, description, status, first_seen_at, updated_at, last_seen_at, url, source, "
             "source_job_id, score, seniority) VALUES(?,?,?,'QUALIFIED','2026-12-01','2026-12-01','2026-12-01','https://x','t',?,80,'entry')",
             (f"Co{i}", "Software Engineer", "Entry level C++", f"k{i}"))
    add(0)
    go = threading.Event()
    go.set()
    t0 = time.time()
    real_time = time.time
    # make the 20-second refill throttle pass quickly
    monkeypatch.setattr(pmod.time, "time", lambda: real_time() + 25 * (real_time() - t0) * 10)
    res = {}
    th = threading.Thread(target=lambda: res.update(p.run_applications(100, live=False, keep_going=go.is_set)))
    th.start()
    time.sleep(0.5)
    add(1)
    time.sleep(6)
    go.clear()
    th.join(10)
    assert res.get("attempted") == 2


def _setup(profile, monkeypatch, apply_fn, workers=4):
    import job_agent.apply.worker as wmod
    from job_agent.config import ConfigStore
    from job_agent.db import DB
    from job_agent.pipeline import Pipeline

    class FakeWorker:
        def __init__(self, *a, **k):
            self.workday_review_first = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def apply(self, **k):
            return apply_fn(**k)

    monkeypatch.setattr(wmod, "BrowserWorker", FakeWorker)
    store = ConfigStore()
    store.save_profile(profile)
    s = store.settings()
    s.llm.backend = "none"
    s.tailor_resume = False
    s.rate_limits.parallel_workers = workers
    s.match.enabled = False
    store.save_settings(s)
    db = DB()
    return Pipeline(store=store, db=db), db


def _job(db, co, ats="greenhouse"):
    return db.x("INSERT INTO jobs(company, title, description, status, first_seen_at, updated_at, last_seen_at, url, source, "
                "source_job_id, score, seniority, ats) VALUES(?,?,?,'QUALIFIED','2026-12-01','2026-12-01','2026-12-01',"
                "'https://x','t',?,80,'entry',?)", (co, "Software Engineer", "Entry level C++", co, ats))


def test_bot_check_never_stalls_the_rest(profile, monkeypatch):
    from job_agent.apply.worker import ApplyResult
    from job_agent.models import JobStatus

    def apply(*, ctx, **k):
        if ctx.company == "Blocked":
            return ApplyResult(JobStatus.BLOCKED, "CAPTCHA shown before submit")
        return ApplyResult(JobStatus.DRY_RUN_OK, "ok")
    p, db = _setup(profile, monkeypatch, apply)
    for co in ("Blocked", "A", "B", "C", "D"):
        _job(db, co, ats=None)
    out = p.run_applications(20, live=False)
    assert out["attempted"] == 5
    assert db.one("SELECT count(*) FROM jobs WHERE status='DRY_RUN_OK'")[0] == 4


def test_at_most_two_browsers_per_ats(profile, monkeypatch):
    from job_agent.apply.worker import ApplyResult
    from job_agent.models import JobStatus
    active, peak, lock = {"n": 0}, {"n": 0}, threading.Lock()

    def apply(**k):
        with lock:
            active["n"] += 1
            peak["n"] = max(peak["n"], active["n"])
        time.sleep(0.05)
        with lock:
            active["n"] -= 1
        return ApplyResult(JobStatus.DRY_RUN_OK, "ok")
    p, db = _setup(profile, monkeypatch, apply, workers=6)
    for i in range(8):
        _job(db, f"Co{i}", ats="ashby")
    out = p.run_applications(20, live=False)
    assert out["attempted"] == 8 and peak["n"] <= 2


def test_greenhouse_takes_four_browsers(profile, monkeypatch):
    from job_agent.apply.worker import ApplyResult
    from job_agent.models import JobStatus
    active, peak, lock = {"n": 0}, {"n": 0}, threading.Lock()

    def apply(**k):
        with lock:
            active["n"] += 1
            peak["n"] = max(peak["n"], active["n"])
        time.sleep(0.5)  # long enough that slow CI machines (Windows) still overlap the browsers
        with lock:
            active["n"] -= 1
        return ApplyResult(JobStatus.DRY_RUN_OK, "ok")
    p, db = _setup(profile, monkeypatch, apply, workers=12)
    for i in range(10):
        _job(db, f"Co{i}", ats="greenhouse")
    out = p.run_applications(20, live=False)
    assert out["attempted"] == 10 and 2 < peak["n"] <= 4


def test_bot_check_retried_later(profile, monkeypatch):
    from job_agent.db import iso
    from job_agent.models import utcnow
    from datetime import timedelta
    p, db = _setup(profile, monkeypatch, lambda **k: None)
    old = _job(db, "Old")
    new = _job(db, "New")
    db.x("UPDATE jobs SET status='BLOCKED', blocker='CAPTCHA challenge after submit (not bypassed)', attempts=1, "
         "updated_at=? WHERE id=?", (iso(utcnow() - timedelta(hours=7)), old))
    db.x("UPDATE jobs SET status='BLOCKED', blocker='CAPTCHA shown before submit', attempts=1, updated_at=? WHERE id=?",
         (iso(utcnow()), new))
    assert p.requeue_bot_checks() == 1
    assert db.job(old)["status"] == "QUALIFIED" and db.job(new)["status"] == "BLOCKED"


def test_captcha_detected_on_test_page():
    """reCAPTCHA's challenge frame is detected (never interacted with). Uses a local page, no network."""
    import pytest
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        pytest.skip("playwright not installed")
    from job_agent.apply.worker import BrowserWorker
    try:
        pw = sync_playwright().start()
    except Exception:
        pytest.skip("no browser")
    try:
        try:
            b = pw.chromium.launch()
        except Exception:
            try:
                b = pw.chromium.launch(executable_path="/opt/pw-browsers/chromium")
            except Exception:
                pytest.skip("no browser")
        page = b.new_page()
        page.set_content('<iframe src="about:blank?recaptcha/api2/bframe" width=400 height=500></iframe>')
        w = BrowserWorker.__new__(BrowserWorker)
        assert BrowserWorker._captcha_visible(w, page)
        page.set_content('<form><input name=a></form>')
        assert not BrowserWorker._captcha_visible(w, page)
        b.close()
    finally:
        pw.stop()


def _page():
    import pytest
    try:
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
    except Exception:
        pytest.skip("playwright not available")
    for kw in ({}, {"executable_path": "/opt/pw-browsers/chromium"}):
        try:
            b = pw.chromium.launch(**kw)
            return pw, b, b.new_page()
        except Exception:
            continue
    pw.stop()
    pytest.skip("no browser")


def test_false_positive_challenges_are_ignored():
    from job_agent.apply.verification import blocked_before_form, challenge_visible
    pw, b, page = _page()
    try:
        frame = '<iframe src="about:blank?recaptcha/api2/bframe" width=400 height=500></iframe>'
        page.set_content(f'<div style="position:absolute;top:-10000px">{frame}</div>')
        assert not challenge_visible(page)  # parked off screen, as reCAPTCHA keeps an unused challenge
        page.set_content(f'<div style="visibility:hidden">{frame}</div>')
        assert not challenge_visible(page)
        page.set_content(frame)
        assert challenge_visible(page)
        page.set_content("<a>Sign in to apply with LinkedIn</a><form><input name=a><input name=b><textarea></textarea></form>")
        assert blocked_before_form(page, page.inner_text("body")) is None
        page.set_content("<p>Sign in to apply</p>")
        assert blocked_before_form(page, page.inner_text("body"))
    finally:
        b.close()
        pw.stop()


def test_blocked_audit(profile, monkeypatch):
    p, db = _setup(profile, monkeypatch, lambda **k: None)
    a, b2, c = _job(db, "Acme", "ashby"), _job(db, "Beta", "greenhouse"), _job(db, "Gamma", "workday")
    db.x("UPDATE jobs SET status='BLOCKED', blocker='CAPTCHA challenge after submit (not bypassed)', attempts=1 WHERE id=?", (a,))
    db.x("UPDATE jobs SET status='BLOCKED', blocker='bot check or login wall before form', attempts=2 WHERE id=?", (b2,))
    db.x("UPDATE jobs SET status='BLOCKED', blocker='Workday rejected the saved login; check it under Logins' WHERE id=?", (c,))
    out = p.audit_blocked(requeue=True)
    assert out["total"] == 3 and out["recoverable"]["retry"] == 2 and out["recoverable"]["account"] == 1
    assert out["by_ats"] == {"ashby": 1, "greenhouse": 1, "workday": 1}
    assert db.job(a)["status"] == "QUALIFIED" and db.job(c)["status"] == "BLOCKED"


def test_finish_replays_last_answers(profile, monkeypatch):
    import json
    from job_agent.apply.handoff import _last_answers
    p, db = _setup(profile, monkeypatch, lambda **k: None)
    j = _job(db, "Acme")
    aid = db.start_attempt(j, "live")
    db.x("UPDATE attempts SET fields=? WHERE id=?", (json.dumps([
        {"label": "Why Acme?", "value": "Because of the trading systems work.", "source": "generated"},
        {"label": "Gender", "value": "[redacted]", "source": "eeo"},
        {"label": "Resume", "value": "First_Last_Resume.pdf", "source": "resume:original"}]), aid))
    answers, cover = _last_answers(p, j)
    assert answers == {"why acme": "Because of the trading systems work."} and cover is None


def test_crashed_browser_restarts_and_keeps_applying(profile, monkeypatch):
    """A browser that crashes on start-up is replaced; the run still sends everything."""
    import job_agent.apply.worker as wmod
    import job_agent.pipeline as pmod
    from job_agent.apply.worker import ApplyResult
    from job_agent.config import ConfigStore
    from job_agent.db import DB
    from job_agent.models import JobStatus
    from job_agent.pipeline import Pipeline

    starts = {"n": 0}

    class FlakyWorker:
        def __init__(self, *a, **k):
            self.workday_review_first = 0

        def __enter__(self):
            starts["n"] += 1
            if starts["n"] == 1:
                raise IndexError("list index out of range")
            return self

        def __exit__(self, *a):
            return False

        def apply(self, **k):
            return ApplyResult(JobStatus.DRY_RUN_OK, "ok")

    monkeypatch.setattr(wmod, "BrowserWorker", FlakyWorker)
    monkeypatch.setattr(pmod.time, "sleep", lambda s: None)
    store = ConfigStore()
    store.save_profile(profile)
    s = store.settings()
    s.llm.backend = "none"
    s.tailor_resume = False
    s.rate_limits.parallel_workers = 1
    s.match.enabled = False
    store.save_settings(s)
    db = DB()
    p = Pipeline(store=store, db=db)
    for i in range(3):
        db.x("INSERT INTO jobs(company, title, description, status, first_seen_at, updated_at, last_seen_at, url, source, "
             "source_job_id, score, seniority) VALUES(?,?,?,'QUALIFIED','2026-12-01','2026-12-01','2026-12-01','https://x','t',?,80,'entry')",
             (f"Co{i}", f"Software Engineer {i}", "Entry level C++", f"k{i}"))
    left = {"n": 30}

    def keep():
        left["n"] -= 1
        return left["n"] > 0 and db.one("SELECT count(*) FROM jobs WHERE status='QUALIFIED'")[0] > 0

    out = p.run_applications(20, live=False, keep_going=keep)
    assert out["attempted"] == 3
    assert any("IndexError" in e and "worker" not in e.split(" at ")[0] for e in out.get("errors", []))
    assert starts["n"] >= 2


def test_health_flags_a_frozen_agent(profile):
    from job_agent.__main__ import health
    from job_agent.config import ConfigStore
    from job_agent.db import DB
    from job_agent.pipeline import Pipeline

    store = ConfigStore()
    store.save_profile(profile)
    p = Pipeline(store=store, db=DB())
    p.set_state("stopped")
    assert health(p)[0] == 0
    p.set_state("running")
    p.db.set_state("apply_progress", {"at": "2020-01-01T00:00:00+00:00"})
    assert health(p)[0] == 3
    from job_agent.db import iso
    from job_agent.models import utcnow
    p.db.set_state("watchdog", {"at": iso(utcnow())})
    assert health(p)[0] == 0


def test_no_browser_opens_while_the_queue_is_empty(profile, monkeypatch):
    import job_agent.apply.worker as wmod
    import job_agent.pipeline as pmod
    from job_agent.config import ConfigStore
    from job_agent.db import DB
    from job_agent.pipeline import Pipeline

    opened = {"n": 0}

    class CountingWorker:
        def __init__(self, *a, **k):
            self.workday_review_first = 0

        def __enter__(self):
            opened["n"] += 1
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(wmod, "BrowserWorker", CountingWorker)
    monkeypatch.setattr(pmod.time, "sleep", lambda s: None)
    store = ConfigStore()
    store.save_profile(profile)
    s = store.settings()
    s.llm.backend = "none"
    s.rate_limits.parallel_workers = 4
    s.match.enabled = False
    store.save_settings(s)
    p = Pipeline(store=store, db=DB())
    left = {"n": 40}

    def keep():
        left["n"] -= 1
        return left["n"] > 0

    p.run_applications(20, live=False, keep_going=keep)
    assert opened["n"] == 0


def test_same_role_never_repeated(profile):
    from job_agent.config import ConfigStore
    from job_agent.db import DB
    from job_agent.models import role_key
    from job_agent.pipeline import Pipeline

    assert role_key("Acme Inc", "Software Engineer (NYC)") == role_key("Acme", "Software Engineer - New York, NY")
    assert role_key("Acme", "Software Engineer, Payments") != role_key("Acme", "Software Engineer, Infrastructure")
    store = ConfigStore()
    store.save_profile(profile)
    db = DB()
    p = Pipeline(store=store, db=db)
    for i, (t, st) in enumerate([("Software Engineer (NYC)", "SUBMITTED_CONFIRMED"),
                                 ("Software Engineer - Remote", "QUALIFIED"),
                                 ("Software Engineer, Payments", "QUALIFIED")]):
        db.x("INSERT INTO jobs(company, title, status, first_seen_at, updated_at, last_seen_at, url, source, source_job_id, "
             "applied_at) VALUES('Acme',?,?,'2026-12-01','2026-12-01','2026-12-01','https://x','t',?,'2026-12-01')",
             (t, st, f"r{i}"))
    assert db.already_applied("Acme", "Software Engineer (New York)", None)
    assert p.skip_repeat_roles() == 1
    assert db.one("SELECT status FROM jobs WHERE title='Software Engineer, Payments'")[0] == "QUALIFIED"


def test_company_rests_a_week_after_five_sends(profile, monkeypatch):
    from job_agent.apply.worker import ApplyResult
    from job_agent.db import iso, utcnow
    from job_agent.models import JobStatus
    p, db = _setup(profile, monkeypatch, lambda **k: ApplyResult(JobStatus.DRY_RUN_OK, "ok"))
    for i in range(5):
        j = _job(db, "BusyCo")
        db.x("UPDATE jobs SET status='SUBMITTED_CONFIRMED', applied_at=?, title=?, source_job_id=? WHERE id=?",
             (iso(utcnow()), f"Role {i}", f"b{i}", j))
    _job(db, "BusyCo")
    _job(db, "OtherCo")
    names = [r["company"] for r in p.queue(limit=10)]
    assert "OtherCo" in names and "BusyCo" not in names
    db.x("UPDATE jobs SET applied_at='2026-01-01T00:00:00+00:00' WHERE status='SUBMITTED_CONFIRMED'")
    assert "BusyCo" in [r["company"] for r in p.queue(limit=10)]


def test_needs_you_jobs_requeue_when_now_answerable(profile, monkeypatch):
    import json
    from job_agent.apply.worker import ApplyResult
    from job_agent.models import JobStatus
    p, db = _setup(profile, monkeypatch, lambda **k: ApplyResult(JobStatus.DRY_RUN_OK, "ok"))
    a, b = _job(db, "AnsCo"), _job(db, "OpenCo")
    for j, label in ((a, "Can you write production level code?"), (b, "What did you get when you cracked the code?")):
        db.x("UPDATE jobs SET status='NEEDS_REVIEW', attempts=1 WHERE id=?", (j,))
        db.x("INSERT INTO attempts(job_id, mode, started_at, status, questions) VALUES(?,?,?,?,?)",
             (j, "live", "2026-12-12", "NEEDS_REVIEW",
              json.dumps([{"label": label, "type": "radio" if j == a else "text", "options": ["Yes", "No"] if j == a else []}])))
    assert p.requeue_answerable() == 1
    assert db.one("SELECT status FROM jobs WHERE id=?", (a,))[0] == "QUALIFIED"
    assert db.one("SELECT status FROM jobs WHERE id=?", (b,))[0] == "NEEDS_REVIEW"
    # a job that hit 5 tries on a question that is now answered comes back and is not failed again
    db.x("UPDATE jobs SET status='FAILED', blocker='tried 5 times without getting through', attempts=5 WHERE id=?", (a,))
    assert p.requeue_answerable() == 1
    p.skip_capped_companies()
    assert db.one("SELECT status FROM jobs WHERE id=?", (a,))[0] == "QUALIFIED"
    assert a in [r["id"] for r in p.queue(limit=10)]


def test_unknown_required_upload_stays_in_needs_you(profile, monkeypatch):
    import json
    from job_agent.apply.worker import ApplyResult
    from job_agent.models import JobStatus
    p, db = _setup(profile, monkeypatch, lambda **k: ApplyResult(JobStatus.DRY_RUN_OK, "ok"))
    j = _job(db, "Fictional Policy Lab")
    db.x("UPDATE jobs SET status='NEEDS_REVIEW', attempts=8 WHERE id=?", (j,))
    db.x("INSERT INTO attempts(job_id, mode, started_at, status, questions) VALUES(?,?,?,?,?)",
         (j, "live", "2026-12-18", "NEEDS_REVIEW",
          json.dumps([{"label": "Proposal: Please upload a file of no more than 1-2 pages", "reason": "upload"}])))
    assert p.requeue_answerable() == 0
    assert db.one("SELECT status FROM jobs WHERE id=?", (j,))[0] == "NEEDS_REVIEW"


def test_widget_held_job_gets_one_try_per_update(profile, monkeypatch):
    # a dropdown the filler failed on 3+ times waits, but an update may fix it: one new try per update, not never
    import json
    from job_agent.apply.worker import ApplyResult
    from job_agent.models import JobStatus
    p, db = _setup(profile, monkeypatch, lambda **k: ApplyResult(JobStatus.DRY_RUN_OK, "ok"))
    j = _job(db, "Fictional Ledger Co")

    def hold():
        db.x("UPDATE jobs SET status='NEEDS_REVIEW', attempts=3 WHERE id=?", (j,))
    hold()
    db.x("INSERT INTO attempts(job_id, mode, started_at, status, questions) VALUES(?,?,?,?,?)",
         (j, "live", "2026-12-22", "NEEDS_REVIEW",
          json.dumps([{"label": "Please select the country you hold citizenship in", "reason": "widget not fillable",
                       "required": True}])))
    db.set_state("version_log", [{"sha": "aaa", "at": "2026-12-22", "subject": ""}])
    assert p.requeue_answerable() == 1  # first check on this version: one try
    hold()
    assert p.requeue_answerable() == 0  # same version: the filler would fail the same way
    db.set_state("version_log", [{"sha": "aaa"}, {"sha": "bbb", "at": "2026-12-23", "subject": ""}])
    assert p.requeue_answerable() == 1  # an update may have fixed the widget
    assert db.one("SELECT status FROM jobs WHERE id=?", (j,))[0] == "QUALIFIED"


def test_site_maintenance_is_not_a_try(profile, monkeypatch):
    from job_agent.apply.worker import ApplyResult
    from job_agent.models import JobStatus
    p, db = _setup(profile, monkeypatch,
                   lambda **k: ApplyResult(JobStatus.FAILED_RETRYABLE, "Workday site under maintenance; tried again in 3 hours"))
    a, b = _job(db, "WdA", ats="workday"), _job(db, "WdB", ats="workday")
    p.run_applications(1, live=False)
    rows = db.q("SELECT status, attempts, not_before FROM jobs WHERE id IN (?,?)", (a, b))
    assert all(r["status"] == "QUALIFIED" and r["not_before"] and not r["attempts"] for r in rows)


def test_low_challenge_sites_first_within_same_area(profile, monkeypatch):
    from job_agent.apply.worker import ApplyResult
    from job_agent.db import iso, utcnow
    from job_agent.models import JobStatus
    p, db = _setup(profile, monkeypatch, lambda **k: ApplyResult(JobStatus.DRY_RUN_OK, "ok"))
    for i in range(6):  # history: ashby always challenged, greenhouse never
        for ats, reason in (("ashby", "CAPTCHA shown before submit"), ("greenhouse", "confirmation shown")):
            j = _job(db, f"H{ats}{i}", ats=ats)
            db.x("UPDATE jobs SET status='SKIPPED' WHERE id=?", (j,))
            db.x("INSERT INTO attempts(job_id, mode, started_at, finished_at, status, reason) VALUES(?,?,?,?,?,?)",
                 (j, "live", iso(utcnow()), iso(utcnow()), "x", reason))
    _job(db, "AshCo", ats="ashby")
    _job(db, "GhCo", ats="greenhouse")
    names = [r["company"] for r in p.queue(limit=10)]
    assert names.index("GhCo") < names.index("AshCo")


def test_new_resume_rescores_queue(profile, monkeypatch):
    from job_agent.apply.worker import ApplyResult
    from job_agent.models import JobStatus
    p, db = _setup(profile, monkeypatch, lambda **k: ApplyResult(JobStatus.DRY_RUN_OK, "ok"))
    s = p.settings
    s.match.enabled = True
    p.store.save_settings(s)
    j = _job(db, "MatchCo")
    p.match_jobs(limit=0)
    db.x("UPDATE jobs SET match_score=1 WHERE id=?", (j,))
    p.match_jobs(limit=0)
    assert db.one("SELECT match_score FROM jobs WHERE id=?", (j,))[0] == 1  # unchanged resume: kept
    prof = p.store.profile()
    prof.pending_resume_additions = "Built a Python agent with Playwright and SQLite"
    p.store.save_profile(prof)
    p.match_jobs(limit=0)
    assert db.one("SELECT match_score FROM jobs WHERE id=?", (j,))[0] != 1  # matched again


def test_site_that_lets_some_through_gets_a_try_every_30_minutes(profile, monkeypatch):
    from datetime import timedelta
    from job_agent.apply.worker import ApplyResult
    from job_agent.db import iso, utcnow
    from job_agent.models import JobStatus
    p, db = _setup(profile, monkeypatch, lambda **k: ApplyResult(JobStatus.DRY_RUN_OK, "ok"))
    monkeypatch.setattr(type(p), "PER_COMPANY_CAPTCHA", ())  # site-wide behaviour
    old = iso(utcnow() - timedelta(days=1))
    for i in range(10):
        j = _job(db, f"AshHist{i}", ats="ashby")
        st, why = ("BLOCKED", "CAPTCHA challenge after submit") if i < 6 else ("SUBMITTED_CONFIRMED", "confirmation shown")
        db.x("INSERT INTO attempts(job_id, mode, started_at, finished_at, status, reason) VALUES(?,?,?,?,?,?)",
             (j, "live", old, old, st, why))
    assert "ashby" in p.bot_check_heavy_ats()
    assert "ashby" not in p.walled_ats()  # 40% get through: tried again
    j = _job(db, "AshNow", ats="ashby")
    now = iso(utcnow() - timedelta(minutes=10))
    db.x("INSERT INTO attempts(job_id, mode, started_at, finished_at, status, reason) VALUES(?,?,?,?,?,?)",
         (j, "live", now, now, "BLOCKED", "CAPTCHA challenge after submit"))
    assert "ashby" in p.walled_ats()  # but only one try per 30 minutes


def test_greenhouse_board_probe_finds_unknown_employers(profile, monkeypatch):
    from job_agent.config import ConfigStore
    from job_agent.db import DB
    from job_agent.models import RawJob
    from job_agent.pipeline import Pipeline
    store = ConfigStore()
    store.save_profile(profile)
    db = DB()
    for i, co in enumerate(["Example Learning", "Nowhere Corp", "Example Learning"]):
        db.upsert_job(RawJob(source="jooble", source_job_id=str(i), company=co, title=f"Software Engineer {i}",
                             location="New York, NY", description="", url=f"https://jooble.org/{i}"))
    p = Pipeline(store=store, db=db)
    asked = []

    def fake(url, **k):
        asked.append(url)
        if url.endswith("/examplelearning"):
            return {"name": "Example Learning"}
        raise RuntimeError("404")
    monkeypatch.setattr(p.http, "get_json", fake)
    assert p.probe_greenhouse_boards() == [("greenhouse", "examplelearning", "Example Learning")]
    assert p.probe_greenhouse_boards() == []  # each employer is checked once a month
    assert len(asked) == 2


ASHBY_FORM = """<form id=application-form>
<div data-field-path="a"><fieldset class="ashby-application-form-input-checkbox-group">
<label class="_heading _required_x ashby-application-form-question-title" for="a">Do you require US visa sponsorship?</label>
<div><span class="ashby-application-form-input-checkbox-group-option-checkbox"><input type=checkbox id=a0 name="No"></span><label for=a0>No</label></div>
<div><span class="ashby-application-form-input-checkbox-group-option-checkbox"><input type=checkbox id=a1 name="Yes"></span><label for=a1>Yes</label></div>
</fieldset></div>
<div data-field-path="b"><fieldset><label class="_heading _required_x ashby-application-form-question-title" for="b">How did you hear about this opportunity?</label>
<div><input type=radio id=b0 name=b value="LinkedIn"><label for=b0>LinkedIn</label></div>
<div><input type=radio id=b1 name=b value="Company website"><label for=b1>Company website</label></div>
</fieldset></div>
</form>"""


def test_ashby_option_lists_read_as_one_required_question():
    from playwright.sync_api import sync_playwright
    from job_agent.apply.worker import EXTRACT_JS
    with sync_playwright() as pw:
        try:
            b = pw.chromium.launch()
        except Exception:
            try:
                b = pw.chromium.launch(executable_path="/opt/pw-browsers/chromium")
            except Exception:
                pytest.skip("no browser")
        page = b.new_page()
        page.set_content(ASHBY_FORM)
        got = [(f["type"], f["label"], f["required"], f["options"]) for f in page.evaluate(EXTRACT_JS)]
        b.close()
    assert got == [("checkbox_group", "Do you require US visa sponsorship?", True, ["No", "Yes"]),
                   ("radio", "How did you hear about this opportunity?", True, ["LinkedIn", "Company website"])]


def test_workday_rests_a_day_after_its_security_check(profile):
    from job_agent.config import ConfigStore
    from job_agent.db import DB
    from job_agent.models import RawJob
    from job_agent.pipeline import Pipeline
    store = ConfigStore()
    store.save_profile(profile)
    s = store.settings()
    s.live_mode = True
    store.save_settings(s)
    db = DB()
    p = Pipeline(store=store, db=db)
    assert "workday" not in p.walled_ats()
    jid, _ = db.upsert_job(RawJob(source="workday", source_job_id="w1", company="Acme", title="Software Engineer",
                                  location="New York, NY", description="", url="https://acme.wd5.myworkdayjobs.com/x",
                                  ats="workday", ats_company="acme/wd5/x", ats_job_id="1"))
    a = db.start_attempt(jid, "live")
    db.x("UPDATE attempts SET reason='Workday site refused the browser (Cloudflare block page, bot check, not bypassed)', "
         "status='BLOCKED', ats='workday' WHERE id=?", (a,))
    assert "workday" in p.walled_ats() and p.workday_resting()


def test_ai_retry_of_open_question_only_after_update_or_profile_change(profile, monkeypatch):
    import json
    from job_agent.apply.worker import ApplyResult
    from job_agent.models import JobStatus
    p, db = _setup(profile, monkeypatch, lambda **k: ApplyResult(JobStatus.DRY_RUN_OK, "ok"))
    s = p.settings
    s.llm.backend = "claude_code"
    p.store.save_settings(s)
    j = _job(db, "EssayCo")

    def hold():
        db.x("UPDATE jobs SET status='NEEDS_REVIEW', attempts=2 WHERE id=?", (j,))
    hold()
    db.x("INSERT INTO attempts(job_id, mode, started_at, status, questions) VALUES(?,?,?,?,?)",
         (j, "live", "2026-12-20", "NEEDS_REVIEW",
          json.dumps([{"label": "Tell us one fun fact about yourself.", "type": "textarea",
                       "reason": "weak answer held back: does not answer every part"}])))
    db.set_state("version_log", [{"sha": "aaa", "at": "2026-12-20", "subject": ""}])
    assert p.requeue_answerable() == 1  # the AI gets one go
    hold()
    assert p.requeue_answerable() == 0  # nothing changed: the same answer would be held again
    assert p.requeue_answerable() == 0
    db.set_state("version_log", [{"sha": "aaa"}, {"sha": "bbb", "at": "2026-12-21", "subject": ""}])
    assert p.requeue_answerable() == 1  # an update may answer it now
    hold()
    prof = p.store.profile()
    prof.saved_answers["fun fact"] = "I restore vintage bikes."
    p.store.save_profile(prof)
    assert p.requeue_answerable() == 1  # so may a new saved answer
