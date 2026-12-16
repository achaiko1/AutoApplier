"""Dashboard + JSON API (FastAPI). Binds to localhost by default.

Set JOB_AGENT_DASHBOARD_TOKEN to require `Authorization: Bearer <token>` (or
?token=) when exposing it beyond localhost (e.g. on a server).
"""
from __future__ import annotations

import json
import logging
import re
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from fastapi import Body, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from ..config import Profile, Settings, data_dir
from ..db import iso
from ..models import utcnow
from ..pipeline import Pipeline
from ..profile.answers import norm_q
from ..scheduler import Scheduler
from ..sources import REGISTRY
from ..sources.catalog import CATALOG

STATIC = Path(__file__).parent / "static"


log = logging.getLogger("job_agent.web")


def create_app(p: Pipeline, sched: Scheduler | None = None) -> FastAPI:
    app = FastAPI(title="Job Agent", docs_url=None, redoc_url=None)
    token = os.environ.get("JOB_AGENT_DASHBOARD_TOKEN")

    def auth(request: Request) -> None:
        if not token:
            return
        got = request.headers.get("authorization", "").removeprefix("Bearer ").strip() or request.query_params.get("token")
        if got != token:
            raise HTTPException(401, "unauthorized")

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        # no-store: after an automatic update the browser must load the new page, not a cached copy
        return HTMLResponse((STATIC / "index.html").read_text(encoding="utf-8"),
                            headers={"Cache-Control": "no-store, max-age=0"})

    # ---------------------------------------------------------------- status & control
    @app.get("/api/status", dependencies=[Depends(auth)])
    def status() -> dict:
        s = p.settings
        counts = {r["status"]: r["n"] for r in p.db.q("SELECT status, count(*) n FROM jobs GROUP BY status")}
        att = p.db.one("SELECT count(*) FROM attempts")[0]
        ok = counts.get("SUBMITTED_CONFIRMED", 0)
        fails = sum(counts.get(k, 0) for k in ("FAILED", "BLOCKED", "SUBMISSION_UNCERTAIN"))
        events = [dict(r) for r in p.db.q("SELECT ts, level, kind, message, job_id FROM events ORDER BY id DESC LIMIT 40")]
        return {"state": p.state(), "live_mode": s.live_mode, "daily_limit": s.daily_limit,
                "submitted_today": p.submitted_today(),
                "confirmed_today": p.db.count_today(("SUBMITTED_CONFIRMED",), p._tz_offset()), "counts": counts, "attempts": att,
                "success_rate": round(100 * ok / (ok + fails), 1) if ok + fails else None,
                "next_cycle_at": p.db.get_state("next_cycle_at"), "last_cycle": p.db.get_state("last_cycle"),
                "busy": bool(sched and sched.busy), "events": events, "kill_file": (p.store.root / "KILL").exists(),
                "scan_interval_minutes": s.scan_interval_minutes, "ai": _ai_status(s), "oncall": _oncall_status()}

    def _oncall_status() -> dict:
        try:
            from ..oncall import fixer
            chk = p.db.get_state("oncall") or {}
            act = fixer.active()
            return {"enabled": p.settings.oncall.enabled, "checked_at": chk.get("at"),
                    "findings": [f.get("summary") for f in chk.get("findings", [])][:5],
                    "notice": p.db.get_state("oncall_notice"),
                    "report": {k: v for k, v in (p.db.get_state("oncall_report") or {}).items()
                               if k in ("at", "status", "headline", "issues", "delivered")} or None,
                    "history": p.db.get_state("oncall_reports") or [],
                    "versions": ((p.db.get_state("version_checkpoints") or [{}])[-1].get("versions") or [])[-4:],
                    "fix": {k: act.get(k) for k in ("status", "summary", "fix_sha")} if act else None}
        except Exception as e:
            return {"error": str(e)[:200]}

    @app.get("/api/metrics", dependencies=[Depends(auth)])
    def metrics(hours: float = 24) -> dict:
        from ..metrics import platform_metrics
        return platform_metrics(p.db, hours, p.settings.rate_limits.parallel_workers) | {
            "worker_bench": p.db.get_state("worker_bench", {}) or {}}

    @app.get("/api/inference", dependencies=[Depends(auth)])
    def inference(hours: float = 24) -> dict:
        """Local GPU model vs cloud: requests, latency, tokens/s, cache, fallbacks, queue, GPU/VRAM/RAM/CPU."""
        from ..inference import store, sysstats
        from ..inference.router import get_router
        from ..metrics import platform_metrics
        s = p.settings
        r = get_router(s.llm.local) if s.llm.backend != "none" else None
        try:
            sent_per_hour = platform_metrics(p.db, hours, s.rate_limits.parallel_workers)["total"]["sent_per_hour"]
        except Exception:
            sent_per_hour = None
        from ..inference import learning
        try:
            learned = learning.status(s.llm.local) if r else None
        except Exception:
            learned = None
        return {"local": r.status() if r else {"enabled": False}, "usage": store.summary(hours), "learning": learned,
                "system": sysstats.snapshot(), "sent_per_hour": sent_per_hour}

    def _ai_status(s) -> dict:
        from ..profile.llm import LLM, limit_state
        from ..usage import today
        llm = LLM(s.llm, s.api_budget.max_llm_calls_per_application)
        t = today()
        return {"backend": s.llm.backend, "ready": llm.configured, "on_limit": s.llm.on_limit,
                "limited_until": (llm.waiting() or {}).get("until"), "limit_reason": (llm.waiting() or {}).get("reason"),
                "claude_limited_until": limit_state().get("until"),
                "fallback": "ChatGPT (Codex CLI)" if llm.fallback is not None else None,
                "fallback_limited_until": limit_state("codex").get("until"),
                "calls_today": t["day"].get("calls", 0), "usd_today": t["day"].get("usd", 0.0),
                "usd_month": t["month"].get("usd", 0.0), "daily_cap_usd": s.api_budget.anthropic_daily_usd,
                "monthly_cap_usd": s.api_budget.anthropic_monthly_usd}

    @app.post("/api/control", dependencies=[Depends(auth)])
    def control(action: str = Body(..., embed=True)) -> dict:
        if action in ("start", "pause", "stop"):
            p.set_state({"start": "running", "pause": "paused", "stop": "stopped"}[action])
            if action == "start" and sched:
                sched.poke()
        elif action == "run_now":
            if p.state() == "stopped":
                p.set_state("paused")  # discovery only until started
            sched and sched.poke()
        elif action == "requalify":
            p.requalify_all()
            sched and sched.poke()
        else:
            raise HTTPException(400, "unknown action")
        return {"ok": True, "state": p.state()}

    @app.post("/api/live", dependencies=[Depends(auth)])
    def live(enabled: bool = Body(...), confirm: str = Body("")) -> dict:
        if enabled:
            if confirm != "SUBMIT REAL APPLICATIONS":
                raise HTTPException(400, "type the confirmation phrase to enable live mode")
            p.enable_live()
        else:
            p.disable_live()
        return {"live_mode": p.settings.live_mode}

    # ---------------------------------------------------------------- jobs
    @app.get("/api/jobs", dependencies=[Depends(auth)])
    def jobs(status: str = "", q: str = "", limit: int = 100, offset: int = 0) -> dict:
        where, args = ["duplicate_of IS NULL"], []
        if status:
            st = status.split(",")
            where.append(f"status IN ({','.join('?' * len(st))})")
            args += st
        if q:
            where.append("(company LIKE ? OR title LIKE ? OR location LIKE ?)")
            args += [f"%{q}%"] * 3
        w = " AND ".join(where)
        total = p.db.one(f"SELECT count(*) FROM jobs WHERE {w}", args)[0]
        rows = p.db.q(f"SELECT id, company, title, location, status, score, geo_priority, geo_label, posted_at, "
                      f"first_seen_at, applied_at, ats, apply_url, url, blocker, sources, workplace_type, seniority, "
                      f"resume_path FROM jobs WHERE {w} ORDER BY COALESCE(applied_at, first_seen_at) DESC, score DESC "
                      f"LIMIT ? OFFSET ?", (*args, limit, offset))
        return {"total": total, "jobs": [dict(r) for r in rows]}

    @app.get("/api/jobs/{job_id}", dependencies=[Depends(auth)])
    def job(job_id: int) -> dict:
        r = p.db.job(job_id)
        if not r:
            raise HTTPException(404)
        d = dict(r)
        d["score_detail"] = json.loads(d.get("score_detail") or "null")
        d["account"] = _account_brief(d.get("account_id"))
        d["attempts_log"] = [dict(a) | {"questions": json.loads(a["questions"] or "[]"), "fields": json.loads(a["fields"] or "[]")}
                             for a in p.db.q("SELECT * FROM attempts WHERE job_id=? ORDER BY id DESC", (job_id,))]
        return d

    @app.post("/api/jobs/{job_id}/action", dependencies=[Depends(auth)])
    def job_action(job_id: int, action: str = Body(..., embed=True), value: str = Body("", embed=True)) -> dict:
        if action == "skip":
            p.db.update_job(job_id, status="SKIPPED", blocker="skipped from dashboard")
        elif action == "requeue":
            if p.db.possibly_submitted(job_id):
                raise HTTPException(409, "This one may already have reached the employer. Check your email first; "
                                         "if it really wasn't sent, use 'Not sent, apply again'.")
            p.db.update_job(job_id, status="QUALIFIED")
        elif action == "reapply":  # the candidate checked: an uncertain submission did not go through
            ok = set(p.db.get_state("reapply_ok", [])) | {job_id}
            p.db.set_state("reapply_ok", sorted(ok))
            p.db.update_job(job_id, status="QUALIFIED", blocker="you confirmed it wasn't sent")
        elif action == "mark_submitted":  # manual verification of an uncertain submission
            p.db.update_job(job_id, status="SUBMITTED_CONFIRMED", confirmation="verified manually",
                            applied_at=p.db.job(job_id)["applied_at"] or iso(utcnow()))
        elif action == "interview":
            p.db.update_job(job_id, interview_status=value)
        elif action == "notes":
            p.db.update_job(job_id, notes=value)
        else:
            raise HTTPException(400)
        p.db.enqueue("job", f"APP-{job_id:06d}", {"action": action})
        return {"ok": True}

    # ---------------------------------------------------------------- review queue (exceptions only)
    @app.get("/api/review", dependencies=[Depends(auth)])
    def review() -> dict:
        out, questions = [], {}
        for r in p.db.q("SELECT j.id, j.company, j.title, j.location, j.status, j.blocker, j.apply_url, a.questions, a.screenshot "
                        "FROM jobs j LEFT JOIN attempts a ON a.id = (SELECT max(id) FROM attempts WHERE job_id=j.id) "
                        "WHERE j.status IN ('NEEDS_REVIEW','SUBMISSION_UNCERTAIN') "
                        "AND NOT (j.status='SUBMISSION_UNCERTAIN' AND COALESCE(j.applied_at,'') < ?) "
                        "ORDER BY j.updated_at DESC LIMIT 300", (_uncertain_cutoff(),)):
            qs = json.loads(r["questions"] or "[]")
            out.append(dict(r) | {"questions": qs})
            for q in qs:
                k = norm_q(q.get("label", ""))
                if k:
                    e = questions.setdefault(k, {"label": q.get("label"), "options": q.get("options", []),
                                                 "reason": q.get("reason"), "count": 0, "type": q.get("type")})
                    e["count"] += 1
        common = sorted(questions.values(), key=lambda x: -x["count"])
        return {"jobs": out, "questions": common}

    def _uncertain_cutoff() -> str:
        """Sent without a confirmation page: counted as sent; the receipt email confirms it when one arrives.
        It is shown for 6 hours only, then leaves the list."""
        from datetime import timedelta
        from ..db import iso
        from ..models import utcnow
        return iso(utcnow() - timedelta(hours=6))

    def _account_brief(account_id) -> dict | None:
        if not account_id:
            return None
        a = p.db.one("SELECT id, host, portal_url, username, status FROM accounts WHERE id=?", (account_id,))
        return dict(a) if a else None

    @app.get("/api/attention", dependencies=[Depends(auth)])
    def attention() -> dict:
        """Applications that need the candidate, with the exact reason and a direct link."""
        from ..pipeline import form_url
        labels = {"submit_personally": "Employer requires you to submit", "question": "Question needs your answer",
                  "blocked": "Blocked (CAPTCHA or login)", "verify_submission": "Check whether it was submitted"}
        items = []
        for r in p.db.q("SELECT j.*, a.questions AS a_questions, a.screenshot AS a_screenshot FROM jobs j "
                        "LEFT JOIN attempts a ON a.id = (SELECT max(id) FROM attempts WHERE job_id=j.id) "
                        "WHERE j.status IN ('CANDIDATE_ACTION','NEEDS_REVIEW','BLOCKED','SUBMISSION_UNCERTAIN') "
                        "AND NOT (j.status='SUBMISSION_UNCERTAIN' AND COALESCE(j.applied_at,'') < ?) "
                        "ORDER BY j.updated_at DESC LIMIT 500", (_uncertain_cutoff(),)):
            iv = json.loads(r["intervention"] or "null") or {}
            kind = iv.get("kind") or {"CANDIDATE_ACTION": "submit_personally", "BLOCKED": "blocked",
                                      "SUBMISSION_UNCERTAIN": "verify_submission"}.get(r["status"], "question")
            qs = iv.get("questions") or [{"label": q.get("label"), "reason": q.get("reason")}
                                         for q in json.loads(r["a_questions"] or "[]")]
            items.append({"id": r["id"], "company": r["company"], "title": r["title"], "status": r["status"],
                          "kind": kind, "kind_label": labels.get(kind, kind), "reason": iv.get("reason") or r["blocker"] or "",
                          "clause": iv.get("clause") or "", "link": iv.get("url") or form_url(r), "posting": r["url"],
                          "questions": qs, "prepared": iv.get("prepared") or [], "mode": r["application_mode"],
                          "screenshot": re.split(r"[\\/]", r["a_screenshot"] or "")[-1] or None,
                          "has_resume": bool(r["resume_path"]), "updated_at": r["updated_at"],
                          "account": _account_brief(r["account_id"])})
        counts: dict = {}
        for i in items:
            counts[i["kind"]] = counts.get(i["kind"], 0) + 1
        return {"items": items, "counts": counts, "labels": labels}

    @app.post("/api/attention/{job_id}/finish", dependencies=[Depends(auth)])
    def finish(job_id: int) -> dict:
        """Open the application on this computer with every known field filled in; the candidate
        solves any CAPTCHA, answers what is highlighted and presses Submit."""
        from ..apply import handoff
        if p.db.job(job_id) is None:
            raise HTTPException(404)
        return {"started": handoff.start(p, job_id)}

    @app.post("/api/attention/finish_all", dependencies=[Depends(auth)])
    def finish_all() -> dict:
        """Open every CAPTCHA/bot-check item in turn, filled in; the candidate solves the check and submits."""
        from ..apply import handoff
        ids = [r["id"] for r in p.db.q("SELECT id FROM jobs WHERE status IN ('BLOCKED','CANDIDATE_ACTION') "
                                        "ORDER BY updated_at DESC LIMIT 200")]
        # plus queued jobs at companies whose form always shows a CAPTCHA (the agent no longer tries those itself)
        walls = {f"{a}|{c}" for a, c in p.walled_companies(probe=False)}
        if walls:
            ids += [r["id"] for r in p.db.q(
                "SELECT id, COALESCE(ats,'') || '|' || lower(trim(COALESCE(NULLIF(ats_company,''), company))) w FROM jobs "
                "WHERE status='QUALIFIED' AND duplicate_of IS NULL ORDER BY COALESCE(match_score, 0) DESC") if r["w"] in walls
                    and r["id"] not in ids][: max(0, 300 - len(ids))]
        return {"started": handoff.start_batch(p, ids), "total": len(ids), **handoff.batch_status()}

    @app.get("/api/attention/finish_all", dependencies=[Depends(auth)])
    def finish_all_status() -> dict:
        from ..apply import handoff
        return handoff.batch_status()

    # ------------------------------------------------------------ resume match & targeting
    @app.get("/api/matches", dependencies=[Depends(auth)])
    def matches(min_score: float = 90, limit: int = 200) -> dict:
        rows = p.db.q("SELECT id, company, title, location, status, match_score, match_detail, url, geo_priority, "
                      "applied_at FROM jobs WHERE duplicate_of IS NULL AND json_extract(match_detail,'$.deep') IS NOT NULL "
                      "AND match_score >= ? ORDER BY match_score DESC, geo_priority LIMIT ?", (min_score, limit))
        items = []
        for r in rows:
            d = json.loads(r["match_detail"] or "{}")
            items.append({k: r[k] for k in ("id", "company", "title", "location", "status", "match_score", "url",
                                             "geo_priority", "applied_at")} | {"deep": d.get("deep"), "quick": d.get("quick")})
        dist = {k: p.db.one(f"SELECT count(*) FROM jobs WHERE duplicate_of IS NULL AND status='QUALIFIED' AND {cond}")[0]
                for k, cond in (("90+", "json_extract(match_detail,'$.deep.score') >= 90"),
                                ("80-89", "json_extract(match_detail,'$.deep.score') BETWEEN 80 AND 89"),
                                ("below 80", "json_extract(match_detail,'$.deep.score') < 80"),
                                ("not read yet", "json_extract(match_detail,'$.deep') IS NULL"))}
        from ..pipeline import current_tier
        m = p.settings.match
        return {"items": items, "queued": dist, "min_apply": m.min_apply, "tiers": m.tiers,
                "phase": current_tier(p.queue(500), m.tiers) if m.enabled else None}

    @app.get("/api/insights", dependencies=[Depends(auth)])
    def insights() -> dict:
        return {"insights": p.db.get_state("targeting_insights") or {}}

    @app.post("/api/insights/refresh", dependencies=[Depends(auth)])
    def insights_refresh() -> dict:
        return {"insights": p.refresh_insights(force=True) or {}}

    @app.post("/api/match/settings", dependencies=[Depends(auth)])
    def match_settings(min_apply: float = Body(..., embed=True)) -> dict:
        s = p.settings
        s.match.min_apply = max(0.0, min(100.0, float(min_apply)))
        p.store.save_settings(s)
        return {"min_apply": s.match.min_apply}

    @app.get("/api/interviews", dependencies=[Depends(auth)])
    def interviews_list() -> dict:
        return {"interviews": p.interviews()}

    @app.post("/api/interviews", dependencies=[Depends(auth)])
    def interviews_add(company: str = Body(...), role: str = Body(""), stage: str = Body(""), outcome: str = Body(""),
                       interview_date: str = Body(""), notes: str = Body("")) -> dict:
        if not company.strip():
            raise HTTPException(400, "company is required")
        job = p.db.one("SELECT id FROM jobs WHERE lower(company)=lower(?) AND lower(title)=lower(?) ORDER BY id DESC LIMIT 1",
                       (company.strip(), role.strip()))
        iid = p.db.x("INSERT INTO interviews(company, role, stage, outcome, interview_date, notes, job_id, created_at) "
                     "VALUES(?,?,?,?,?,?,?,?)", (company.strip(), role.strip(), stage.strip(), outcome.strip(),
                                                 interview_date.strip(), notes.strip(), job[0] if job else None, iso(utcnow())))
        if job and stage:
            p.db.update_job(job[0], interview_status=stage)
        # interview history changes what "a good match" means: re-read matches with it in mind
        p.db.x("UPDATE jobs SET match_detail=NULL, match_score=NULL WHERE status='QUALIFIED'")
        return {"id": iid}

    @app.delete("/api/interviews/{iid}", dependencies=[Depends(auth)])
    def interviews_delete(iid: int) -> dict:
        p.db.x("DELETE FROM interviews WHERE id=?", (iid,))
        return {"ok": True}

    # ------------------------------------------------------------ portal logins
    @app.get("/api/accounts", dependencies=[Depends(auth)])
    def accounts() -> dict:
        """Logins on employer portals. Usernames only; passwords via /reveal."""
        from ..accounts import Accounts, store_kind
        from ..mailbox import available as gmail_ok
        return {"accounts": Accounts(p.db).list(), "store": store_kind(), "gmail": gmail_ok(),
                "email": p.store.profile().email}

    def _local_only(request: Request) -> None:
        # passwords are only shown on this PC, unless a dashboard token protects remote access
        host = request.client.host if request.client else ""
        if not os.environ.get("JOB_AGENT_DASHBOARD_TOKEN") and host not in ("127.0.0.1", "::1", "localhost", "testclient"):
            raise HTTPException(403, "passwords are only shown on this computer")

    @app.post("/api/accounts/{account_id}/reveal", dependencies=[Depends(auth)])
    def account_reveal(account_id: int, request: Request) -> dict:
        from ..accounts import Accounts
        _local_only(request)
        pw = Accounts(p.db).reveal(account_id)
        if pw is None:
            raise HTTPException(404, "no saved password for this account")
        p.db.log("account", f"password shown in dashboard for account {account_id}")
        return {"password": pw}

    @app.post("/api/accounts", dependencies=[Depends(auth)])
    def account_add(request: Request, portal_url: str = Body(...), username: str = Body(...),
                    password: str = Body(...), job_id: int | None = Body(None)) -> dict:
        """Save a login you already have, so applications on that portal can use it."""
        from ..accounts import Accounts
        _local_only(request)
        if not portal_url.startswith("http") or not username.strip() or not password:
            raise HTTPException(400, "portal link (https://...), username and password are required")
        acc = Accounts(p.db).record(portal_url.strip(), username.strip(), password, job_id=job_id)
        return {"account": acc}

    @app.delete("/api/accounts/{account_id}", dependencies=[Depends(auth)])
    def account_delete(account_id: int, request: Request) -> dict:
        from ..accounts import Accounts
        _local_only(request)
        Accounts(p.db).delete(account_id)
        return {"ok": True}

    @app.post("/api/review/answer", dependencies=[Depends(auth)])
    def answer(label: str = Body(...), answer: str = Body(...), requeue: bool = Body(True)) -> dict:
        prof = p.store.profile()
        prof.saved_answers[norm_q(label)] = answer
        p.store.save_profile(prof)
        n = p.requeue_reviews() if requeue else 0
        return {"ok": True, "requeued": n}

    # ---------------------------------------------------------------- settings & profile
    @app.get("/api/settings", dependencies=[Depends(auth)])
    def get_settings() -> dict:
        return p.settings.model_dump(mode="json")

    @app.put("/api/settings", dependencies=[Depends(auth)])
    def put_settings(data: dict = Body(...)) -> dict:
        cur = p.settings
        data["live_mode"] = cur.live_mode  # live mode only via /api/live
        s = Settings.model_validate(data)
        p.store.save_settings(s)
        return {"ok": True}

    @app.get("/api/profile", dependencies=[Depends(auth)])
    def get_profile() -> dict:
        try:
            p._migrate_settings()  # adds any new confirm-once questions before the Profile tab shows them
        except Exception:
            pass
        d = p.store.profile().model_dump(mode="json")
        d["resume_text"] = d["resume_text"][:2000]
        return d

    @app.put("/api/profile", dependencies=[Depends(auth)])
    def put_profile(data: dict = Body(...)) -> dict:
        cur = p.store.profile().model_dump(mode="json")
        data["resume_text"] = cur["resume_text"]  # managed by uploads
        data["resumes"] = cur["resumes"]
        p.store.save_profile(Profile.model_validate(data))
        return {"ok": True}

    @app.post("/api/resume", dependencies=[Depends(auth)])
    async def upload_resume(file: UploadFile = File(...), label: str = Form("default")) -> dict:
        from ..profile.resume import add_resume
        suffix = Path(file.filename or "resume.pdf").suffix.lower()
        if suffix not in (".pdf", ".docx", ".txt"):
            raise HTTPException(400, "PDF, DOCX or TXT only")
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            shutil.copyfileobj(file.file, tmp)
        rv = add_resume(p.store, Path(tmp.name), label)
        os.unlink(tmp.name)
        return rv.model_dump()

    @app.post("/api/transcript", dependencies=[Depends(auth)])
    async def upload_transcript(file: UploadFile = File(...)) -> dict:
        from ..config import data_dir
        suffix = Path(file.filename or "transcript.pdf").suffix.lower()
        if suffix not in (".pdf", ".docx", ".png", ".jpg"):
            raise HTTPException(400, "PDF, DOCX, PNG or JPG only")
        d = data_dir() / "documents"
        d.mkdir(parents=True, exist_ok=True)
        for old in d.glob("transcript.*"):
            old.unlink()
        dest = d / f"transcript{suffix}"
        with open(dest, "wb") as fh:
            shutil.copyfileobj(file.file, fh)
        return {"ok": True, "file": dest.name}

    @app.get("/api/transcript", dependencies=[Depends(auth)])
    def transcript_info() -> dict:
        from ..apply.worker import transcript_path
        tp = transcript_path()
        return {"file": tp.name if tp else None}

    @app.post("/api/resume/default", dependencies=[Depends(auth)])
    def default_resume(id: str = Body(..., embed=True)) -> dict:
        prof = p.store.profile()
        for r in prof.resumes:
            r.default = r.id == id
        p.store.save_profile(prof)
        return {"ok": True}

    @app.get("/files/resume/{job_id}", dependencies=[Depends(auth)])
    def tailored_file(job_id: int):
        r = p.db.job(job_id)
        if not r or not r["resume_path"] or not Path(r["resume_path"]).exists():
            raise HTTPException(404)
        return FileResponse(r["resume_path"], media_type="application/pdf")

    @app.get("/files/screenshot/{name}", dependencies=[Depends(auth)])
    def screenshot(name: str):
        f = (data_dir() / "screenshots" / Path(name).name)
        if not f.exists():
            raise HTTPException(404)
        return FileResponse(f)

    # ---------------------------------------------------------------- sources
    @app.get("/api/sources", dependencies=[Depends(auth)])
    def sources() -> dict:
        s = p.settings
        last = {r["source"]: dict(r) for r in p.db.q(
            "SELECT source, max(started_at) started_at, found, new, ok, error FROM source_runs GROUP BY source")}
        adapters = []
        for sid, cls in REGISTRY.items():
            t = s.sources.get(sid)
            adapters.append({"id": sid, "name": cls.name, "kind": cls.kind, "category": cls.category, "notes": cls.notes,
                             "enabled": t.enabled if t else cls.default_enabled,
                             "missing": cls.missing_requirements(),
                             "last_run": last.get(sid)})
        comps = p.store.companies()
        return {"adapters": adapters, "catalog": CATALOG,
                "registry": {k: len(v or []) for k, v in comps.items()}}

    @app.get("/api/companies", dependencies=[Depends(auth)])
    def companies() -> dict:
        return p.store.companies()

    @app.post("/api/companies", dependencies=[Depends(auth)])
    def add_company(ats: str = Body(...), slug: str = Body(...), name: str = Body("")) -> dict:
        if ats not in ("greenhouse", "lever", "ashby", "smartrecruiters", "workable"):
            raise HTTPException(400, "unknown ATS")
        jobs = p.resolver.board_jobs(ats, slug) if ats in ("greenhouse", "lever", "ashby") else [1]
        if not jobs:
            raise HTTPException(400, f"no open jobs found on {ats} board '{slug}'")
        added = p.store.add_company(ats, slug, name or slug, note="added from dashboard")
        return {"ok": True, "added": added, "jobs": len(jobs)}

    @app.post("/api/geocode", dependencies=[Depends(auth)])
    def geocode(q: str = Body(..., embed=True)) -> Any:
        try:
            res = p.http.get_json("https://nominatim.openstreetmap.org/search",
                                  params={"q": q, "format": "json", "limit": 5, "polygon_geojson": 1,
                                          "countrycodes": "us", "polygon_threshold": 0.005}, retries=1)
        except Exception as e:
            raise HTTPException(502, str(e))
        out = []
        for r in res:
            g = r.get("geojson") or {}
            poly = None
            if g.get("type") == "Polygon":
                poly = [[c[1], c[0]] for c in g["coordinates"][0]]
            elif g.get("type") == "MultiPolygon":
                biggest = max(g["coordinates"], key=lambda pg: len(pg[0]))
                poly = [[c[1], c[0]] for c in biggest[0]]
            if poly and len(poly) > 400:
                step = len(poly) // 400 + 1
                poly = poly[::step]
            out.append({"name": r.get("display_name"), "lat": float(r["lat"]), "lon": float(r["lon"]), "polygon": poly})
        return out

    @app.get("/api/stats", dependencies=[Depends(auth)])
    def stats() -> dict:
        from ..tracking.sheets import STATS_COLUMNS, Tracker
        t = Tracker(p.db, p.settings.timezone)
        return {"columns": STATS_COLUMNS, "rows": t.daily_stats(30)}

    @app.post("/api/sync", dependencies=[Depends(auth)])
    def sync() -> dict:
        return p.sync()

    return app


def run_server(p: Pipeline, host: str = "127.0.0.1", port: int = 8000, scheduler: bool = True) -> None:
    import uvicorn
    sched = Scheduler(p) if scheduler else None
    if sched:
        sched.start_thread()
    log.info("dashboard listening on http://%s:%s", host, port)
    uvicorn.run(create_app(p, sched), host=host, port=port, log_level="warning", use_colors=False)
