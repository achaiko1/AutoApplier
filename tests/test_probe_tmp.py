"""Regression: a 'why us' question held back as weak must not be re-queued every cycle (2026-12-24)."""
import json

from tests.test_parallel import _job, _setup


def test_weak_held_why_us_answer_is_not_requeued_every_cycle(profile, monkeypatch):
    from job_agent.apply.worker import ApplyResult
    from job_agent.models import JobStatus
    p, db = _setup(profile, monkeypatch, lambda **k: ApplyResult(JobStatus.DRY_RUN_OK, "ok"))
    s = p.settings
    s.llm.backend = "claude_code"
    p.store.save_settings(s)
    j = _job(db, "Meshworks")
    label = "Why are you interested in joining Meshworks? Thoughtful responses are encouraged."

    def hold():
        db.x("UPDATE jobs SET status='NEEDS_REVIEW', attempts=2 WHERE id=?", (j,))
    hold()
    db.x("INSERT INTO attempts(job_id, mode, started_at, status, questions) VALUES(?,?,?,?,?)",
         (j, "live", "2026-12-24", "NEEDS_REVIEW", json.dumps([{
             "label": label, "type": "textarea",
             "reason": "weak answer held back: does not answer every part of the question"}])))
    db.set_state("version_log", [{"sha": "aaa", "at": "2026-12-24", "subject": ""}])
    assert p.requeue_answerable() == 1  # the AI gets one go
    hold()
    assert p.requeue_answerable() == 0  # the rules' template is the answer that was held: no new try
    assert p.requeue_answerable() == 0
    prof = p.store.profile()
    prof.saved_answers["why are you interested in joining meshworks"] = "Your mesh networking work matches mine."
    p.store.save_profile(prof)
    assert p.requeue_answerable() == 1  # the candidate's own answer makes it sendable
