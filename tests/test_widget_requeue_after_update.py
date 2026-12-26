"""A job held 3+ times on a dropdown the filler couldn't fill was never retried, so a later update that fixes
that widget (the citizenship-country list) never reached it: it sat in Needs you for good."""
import json


def test_widget_held_job_gets_one_try_per_update(profile, monkeypatch):
    from tests.test_parallel import _job, _setup
    from job_agent.apply.worker import ApplyResult
    from job_agent.models import JobStatus
    p, db = _setup(profile, monkeypatch, lambda **k: ApplyResult(JobStatus.DRY_RUN_OK, "ok"))
    j = _job(db, "Fictional Ledger Labs")

    def hold():
        db.x("UPDATE jobs SET status='NEEDS_REVIEW', attempts=3 WHERE id=?", (j,))
    hold()
    db.x("INSERT INTO attempts(job_id, mode, started_at, status, questions) VALUES(?,?,?,?,?)",
         (j, "live", "2026-12-23", "NEEDS_REVIEW",
          json.dumps([{"label": "Please select the country you hold citizenship in",
                       "reason": "widget not fillable", "required": True}])))
    db.set_state("version_log", [{"sha": "aaa", "at": "2026-12-23", "subject": ""}])
    assert p.requeue_answerable() == 1  # one try with the current code
    hold()
    assert p.requeue_answerable() == 0  # nothing changed: it would fail the same way
    assert p.requeue_answerable() == 0
    db.set_state("version_log", [{"sha": "aaa"}, {"sha": "bbb", "at": "2026-12-24", "subject": ""}])
    assert p.requeue_answerable() == 1  # an update may have fixed the widget
    assert db.one("SELECT status FROM jobs WHERE id=?", (j,))[0] == "QUALIFIED"


def test_upload_held_job_still_waits_after_update(profile, monkeypatch):
    from tests.test_parallel import _job, _setup
    from job_agent.apply.worker import ApplyResult
    from job_agent.models import JobStatus
    p, db = _setup(profile, monkeypatch, lambda **k: ApplyResult(JobStatus.DRY_RUN_OK, "ok"))
    j = _job(db, "Fictional Grant Office")
    db.x("UPDATE jobs SET status='NEEDS_REVIEW', attempts=4 WHERE id=?", (j,))
    db.x("INSERT INTO attempts(job_id, mode, started_at, status, questions) VALUES(?,?,?,?,?)",
         (j, "live", "2026-12-23", "NEEDS_REVIEW",
          json.dumps([{"label": "Writing sample", "reason": "widget not fillable"},
                      {"label": "Transcript", "reason": "transcript"}])))
    db.set_state("version_log", [{"sha": "ccc", "at": "2026-12-23", "subject": ""}])
    assert p.requeue_answerable() == 0
    assert db.one("SELECT status FROM jobs WHERE id=?", (j,))[0] == "NEEDS_REVIEW"
