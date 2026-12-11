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
