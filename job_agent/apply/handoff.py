"""'Finish' for applications that need the candidate (CAPTCHA, a question only they can answer).

Opens a visible browser window on the candidate's computer, fills the employer's form with
everything the agent knows (same answers and resume it would send), marks the fields still
empty, and leaves the window to the candidate. The agent never solves the CAPTCHA and never
clicks Submit here. When the employer's confirmation shows, the application is recorded as
submitted and the answers the candidate typed are saved for next time.
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Optional

from ..models import JobStatus

log = logging.getLogger("job_agent.handoff")
_RUNNING: set[int] = set()
_LOCK = threading.Lock()


def running() -> list[int]:
    with _LOCK:
        return sorted(_RUNNING)


def start(pipeline, job_id: int) -> bool:
    """Start the Finish window in the background. False if one is already open for this job."""
    with _LOCK:
        if job_id in _RUNNING:
            return False
        _RUNNING.add(job_id)
    threading.Thread(target=_run, args=(pipeline, job_id), name=f"finish-{job_id}", daemon=True).start()
    return True


_BATCH = {"running": False, "done": 0, "total": 0, "submitted": 0}


def batch_status() -> dict:
    return dict(_BATCH)


def start_batch(pipeline, job_ids: list[int]) -> bool:
    """'Finish all': open the waiting applications one after another, each filled in. The next window
    opens when the candidate submits or closes the current one."""
    with _LOCK:
        if _BATCH["running"]:
            return False
        _BATCH.update(running=True, done=0, total=len(job_ids), submitted=0)

    def go():
        try:
            for jid in job_ids:
                with _LOCK:
                    if jid in _RUNNING:
                        continue
                    _RUNNING.add(jid)
                _run(pipeline, jid)
                r = pipeline.db.job(jid)
                with _LOCK:
                    _BATCH["done"] += 1
                    _BATCH["submitted"] += int(bool(r and r["status"] == JobStatus.SUBMITTED_CONFIRMED.value))
        finally:
            with _LOCK:
                _BATCH["running"] = False
    threading.Thread(target=go, name="finish-all", daemon=True).start()
    return True


def _run(pipeline, job_id: int) -> None:
    try:
        _finish(pipeline, job_id)
    except Exception:
        log.exception("Finish window failed")
        pipeline.db.log("apply", f"Finish window for job {job_id} failed", level="warning", job_id=job_id)
    finally:
        with _LOCK:
            _RUNNING.discard(job_id)


def _last_answers(pipeline, job_id: int) -> tuple[dict, Optional[tuple[str, str]]]:
    """Answers the agent filled on earlier tries of this application (newest wins), and the cover letter
    it attached, so Finish can replay them instead of working everything out again."""
    import json
    from ..config import data_dir
    from ..profile.answers import norm_q
    from ..tracking.sheets import app_id
    out: dict = {}
    for a in pipeline.db.q("SELECT fields FROM attempts WHERE job_id=? ORDER BY id", (job_id,)):
        for f in json.loads(a["fields"] or "[]"):
            v, src = f.get("value"), str(f.get("source") or "")
            if not f.get("label") or v in (None, "", "[redacted]", "(hidden)", "checked", "unchecked"):
                continue
            if src.startswith(("resume", "cover", "file")) or src == "default:today":
                continue
            out[norm_q(f["label"])] = v
    covers = sorted((data_dir() / "exports").glob(f"cover_letter_{app_id(job_id)}_*.pdf"),
                    key=lambda p: p.stat().st_mtime)
    return out, ((str(covers[-1]), "cover:ai") if covers else None)


def _finish(pipeline, job_id: int) -> None:
    from ..accounts import Accounts
    from ..pipeline import form_url
    from ..profile.answers import AnswerEngine, JobContext, norm_q
    from ..profile.llm import LLM
    from ..tracking.sheets import app_id
    from ..db import iso
    from ..models import utcnow
    from .worker import BrowserWorker

    r = pipeline.db.job(job_id)
    if r is None:
        return
    if not pipeline.db.claim(r, "finish"):
        log.info("finish %s: already open in another browser", job_id)
        return
    try:
        _finish_claimed(pipeline, r)
    finally:
        pipeline.db.release(job_id)


def _finish_claimed(pipeline, r) -> None:
    from ..accounts import Accounts
    from ..pipeline import form_url
    from ..profile.answers import AnswerEngine, JobContext, norm_q
    from ..profile.llm import LLM
    from ..tracking.sheets import app_id
    from ..db import iso
    from ..models import utcnow
    from .worker import BrowserWorker

    job_id = r["id"]
    s = pipeline.settings
    prof = pipeline.store.profile()
    # replay what the agent already filled on the last try: no AI calls, so the window fills in seconds
    replay, cover = _last_answers(pipeline, job_id)
    prof = prof.model_copy(update={"saved_answers": {**replay, **prof.saved_answers}})
    llm = LLM()
    use_ai = llm.configured and s.application_mode != "deterministic" and not llm.waiting()
    eng = AnswerEngine(prof, generator=llm.generate if use_ai else None,
                       classifier=llm.classify if use_ai else None, chooser=llm.choose if use_ai else None,
                       legal=llm.legal_answer if use_ai else None)
    ctx = JobContext(company=r["company"], title=r["title"], location=r["location"],
                     description=r["description"] or "", geo_priority=r["geo_priority"],
                     applied_before=pipeline.applied_to_company_before(r["company"], job_id))
    override = None
    if r["resume_path"] and Path(r["resume_path"]).exists():
        override = (Path(r["resume_path"]), "tailored-in-place:" + Path(r["resume_path"]).name)
    with BrowserWorker(prof, eng, headless=False, mailbox=pipeline._mailbox(),
                       cover_letter_fn=llm.cover_letter if use_ai else None,
                       experience_years=prof.professional_experience_years,
                       accounts=Accounts(pipeline.db)) as w:
        w.handoff = True
        if cover:
            w.cover_override, w.cover_override_src = cover
        res = w.apply(url=form_url(r), ctx=ctx, live=False, on_submit_click=lambda: None,
                      shot_name=f"{app_id(job_id)}_finish", resume_override=override, job_id=job_id)
    learned = {q["label"]: q["answer"] for q in res.questions if q.get("label") and q.get("answer")}
    if res.status == JobStatus.SUBMITTED_CONFIRMED:
        pipeline.db.update_job(job_id, status=JobStatus.SUBMITTED_CONFIRMED.value, blocker=None,
                               confirmation=res.confirmation, applied_at=r["applied_at"] or iso(utcnow()))
        pipeline.db.log("apply", f"{app_id(job_id)} {r['company']} | {r['title']}: submitted by you (Finish)",
                        job_id=job_id)
        if learned:  # the candidate's own answers: reuse them on the next form that asks the same thing
            p2 = pipeline.store.profile()
            for label, v in learned.items():
                p2.saved_answers.setdefault(norm_q(label), v)
            pipeline.store.save_profile(p2)
    else:
        pipeline.db.log("apply", f"{app_id(job_id)} {r['company']}: Finish window closed without a confirmation",
                        job_id=job_id)
