"""Google Sheets mirror of the SQLite tracker (SQLite stays the source of truth).

Each sync rewrites every tab from the database, so a row can never be
duplicated or lost, even after API outages: a failed sync simply retries next
cycle, and no job is ever re-submitted because of a sync problem.
The "Interview status" and "Notes" columns are read back first, so edits made
directly in the spreadsheet are kept.

Without Google credentials the same tabs are written as CSV files in
data/exports/ (the local fallback).
"""
from __future__ import annotations

import csv
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from ..config import data_dir
from ..db import DB, parse_iso

log = logging.getLogger("job_agent.sheets")

COLUMNS = ["Application ID", "Company", "Job title", "Location", "Work arrangement", "Seniority", "Salary range",
           "Original posting date", "Discovery date and time", "Application date and time", "Discovery source",
           "Original job posting URL", "Direct application URL", "Resume match score", "Geographic priority",
           "Application status", "Submission confirmation", "Resume version used", "Cover letter generated",
           "Error or blocker", "Number of attempts", "Last updated", "Recruiter contact", "Interview status", "Notes",
           "Qualification score", "How it was filled", "Portal login (password is in the dashboard)"]

TABS = {
    "Successfully Submitted": ("SUBMITTED_CONFIRMED", "SUBMISSION_UNCERTAIN"),
    "Pending": ("QUALIFIED", "IN_PROGRESS", "DRY_RUN_OK", "FAILED_RETRYABLE"),
    "Needs Review": ("NEEDS_REVIEW", "CANDIDATE_ACTION"),
    "Blocked": ("BLOCKED",),
    "Failed": ("FAILED", "CLOSED"),
    "Skipped": ("SKIPPED", "UNSUPPORTED"),
}
STATS_COLUMNS = ["Date", "Discovered", "Qualified", "Attempted", "Confirmed submissions", "Uncertain", "Blocked",
                 "Needs review", "Failed", "Skipped", "Duplicates merged", "NYC confirmations", "Success rate"]
STATUS_TEXT = {
    "SUBMITTED_CONFIRMED": "Submitted (confirmed)",
    "SUBMISSION_UNCERTAIN": "Submitted, no confirmation seen yet (check email)",
    "QUALIFIED": "Queued, not applied yet",
    "CANDIDATE_ACTION": "Needs you",
    "NEEDS_REVIEW": "Needs an answer from you",
}
INTERVIEW_TAB = "Interviews & Responses"
STATS_TAB = "Daily Statistics"


ACC_COLS = "acc.host AS acc_host, acc.portal_url AS acc_portal, acc.username AS acc_username"


def app_id(job_id: int) -> str:
    return f"APP-{job_id:06d}"


def _fmt(dt_s: Optional[str], tz: ZoneInfo, date_only: bool = False) -> str:
    dt = parse_iso(dt_s)
    if not dt:
        return "unknown" if date_only else ""
    loc = dt.astimezone(tz)
    return loc.strftime("%Y-%m-%d") if date_only else loc.strftime("%Y-%m-%d %H:%M ET")


def job_row(r, tz: ZoneInfo) -> list:
    prio = {1: "1 - NYC", 2: "2 - Hoboken / Jersey City / North NJ", 3: "3 - Other NYC metro", 4: "4 - Remote US"}.get(r["geo_priority"],
                                                                                             r["geo_label"] or "")
    if r["geo_priority"] == 1 and (r["geo_label"] or "") == "Manhattan":
        prio = "1 - NYC (Manhattan)"
    srcs = ", ".join(json.loads(r["sources"] or "[]")) or r["source"]
    return [app_id(r["id"]), r["company"], r["title"], r["location"], r["workplace_type"] or "", r["seniority"] or "",
            r["salary"] or "", _fmt(r["posted_at"], tz, True), _fmt(r["first_seen_at"], tz), _fmt(r["applied_at"], tz),
            srcs, r["url"], r["apply_url"] or "", _match_cell(r),
            prio, STATUS_TEXT.get(r["status"], r["status"]), r["confirmation"] or "", _resume_cell(r),
            "Yes" if r["cover_letter_generated"] else "No", (r["blocker"] or "")[:500], r["attempts"] or 0,
            _fmt(r["updated_at"], tz), r["recruiter_contact"] or "", r["interview_status"] or "", r["notes"] or "",
            r["score"] if r["score"] is not None else "", _provenance_cell(r), _login_cell(r)]


def _match_cell(r):
    keys = r.keys()
    if "match_score" in keys and r["match_score"] is not None:
        try:
            deep = json.loads(r["match_detail"] or "{}").get("deep")
        except Exception:
            deep = None
        return f"{round(r['match_score'])}" + (f" - {deep.get('archetype', '')}" if deep else " (quick)")
    return r["score_match"] if "score_match" in keys else ""


def _login_cell(r) -> str:
    """Portal link and username only. The password never goes to the Sheet."""
    keys = r.keys()
    if "acc_username" not in keys or not r["acc_username"]:
        return ""
    return f"{r['acc_portal'] or r['acc_host']} | user: {r['acc_username']}"


def _provenance_cell(r) -> str:
    """e.g. 'deterministic mode: 12 from your profile, 5 by rules, 0 AI; resume original; cover letter template'"""
    keys = r.keys()
    try:
        pv = json.loads(r["provenance"] or "{}") if "provenance" in keys else {}
    except (TypeError, json.JSONDecodeError):
        pv = {}
    if not pv:
        return ""
    ai = pv.get("ai_generated", 0) + pv.get("ai_assisted", 0)
    out = (f"{r['application_mode'] or 'assisted'} mode: {pv.get('candidate', 0)} from your profile, "
           f"{pv.get('deterministic', 0)} by rules, {ai} AI ({pv.get('ai_generated', 0)} written, {pv.get('ai_assisted', 0)} assisted)")
    res = (pv.get("resume") or "").replace("resume:", "")
    if res:
        out += f"; resume {res}"
    cov = (pv.get("cover_letter") or "")
    if cov:
        out += f"; cover letter {cov.replace('cover:', '')}"
    return out


def _resume_cell(r) -> str:
    keys = r.keys()
    url = r["resume_url"] if "resume_url" in keys else None
    path = r["resume_path"] if "resume_path" in keys else None
    ver = r["resume_version"] or ""
    kind = ("Your resume, keywords tailored" if "tailored-in-place" in ver else "Tailored by AI" if "tailored-llm" in ver else "Tailored (reordered)" if "tailored" in ver
            else "Original resume" if ver else "")
    name = Path(path).name if path else ver
    label = f"{kind}: {name}" if kind and name else name
    if url:
        return f'=HYPERLINK("{url}", "{label.replace(chr(34), "")}")'
    return f"{kind}: {path}" if path and kind else (path or label)


def _safe(v):
    """Neutralise spreadsheet formulas in scraped text (formula injection)."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@") and not v.startswith("=HYPERLINK(\"https://"):
        return "'" + v
    return v


class Tracker:
    def __init__(self, db: DB, tz_name: str = "America/New_York", spreadsheet_name: str = "SWE Application Tracker",
                 status: Optional[list[list]] = None):
        self.db = db
        self.status = status
        self.tz = ZoneInfo(tz_name)
        self.name = spreadsheet_name
        self._gc = None
        self._sh = None

    # ------------------------------------------------------------------ data
    def _rows(self, statuses: tuple[str, ...]) -> list[list]:
        rows = self.db.q(
            f"SELECT jobs.*, json_extract(score_detail,'$.match_score') AS score_match, {ACC_COLS} FROM jobs "
            f"LEFT JOIN accounts acc ON acc.id = jobs.account_id "
            f"WHERE jobs.status IN ({','.join('?' * len(statuses))}) AND duplicate_of IS NULL "
            f"ORDER BY COALESCE(jobs.applied_at, jobs.updated_at) DESC LIMIT 5000", statuses)
        return [job_row(r, self.tz) for r in rows]

    def interview_rows(self) -> list[list]:
        rows = self.db.q(f"SELECT jobs.*, json_extract(score_detail,'$.match_score') AS score_match, {ACC_COLS} FROM jobs "
                         "LEFT JOIN accounts acc ON acc.id = jobs.account_id "
                         "WHERE interview_status IS NOT NULL AND interview_status <> '' ORDER BY jobs.updated_at DESC")
        return [job_row(r, self.tz) for r in rows]

    def daily_stats(self, days: int = 30) -> list[list]:
        out = []
        today = datetime.now(self.tz).date()
        for i in range(days):
            d = today - timedelta(days=i)
            start = datetime(d.year, d.month, d.day, tzinfo=self.tz).astimezone(timezone.utc).isoformat(timespec="seconds")
            end = (datetime(d.year, d.month, d.day, tzinfo=self.tz) + timedelta(days=1)).astimezone(timezone.utc).isoformat(timespec="seconds")
            one = lambda sql, *a: self.db.one(sql, a)[0]
            disc = one("SELECT count(*) FROM jobs WHERE first_seen_at>=? AND first_seen_at<? AND duplicate_of IS NULL", start, end)
            dups = one("SELECT count(*) FROM jobs WHERE first_seen_at>=? AND first_seen_at<? AND duplicate_of IS NOT NULL", start, end)
            qual = one("SELECT count(*) FROM jobs WHERE first_seen_at>=? AND first_seen_at<? AND score IS NOT NULL "
                       "AND status NOT IN ('REJECTED','DUPLICATE')", start, end)
            att = {r[0]: r[1] for r in self.db.q(
                "SELECT status, count(DISTINCT job_id) FROM attempts WHERE started_at>=? AND started_at<? GROUP BY status",
                (start, end))}
            attempted = one("SELECT count(DISTINCT job_id) FROM attempts WHERE started_at>=? AND started_at<?", start, end)
            conf = att.get("SUBMITTED_CONFIRMED", 0)
            nyc = one("SELECT count(*) FROM jobs WHERE status='SUBMITTED_CONFIRMED' AND geo_priority=1 "
                      "AND applied_at>=? AND applied_at<?", start, end)
            rate = f"{100 * conf / attempted:.0f}%" if attempted else ""
            if not any([disc, attempted]):
                continue
            out.append([d.isoformat(), disc, qual, attempted, conf, att.get("SUBMISSION_UNCERTAIN", 0),
                        att.get("BLOCKED", 0), att.get("NEEDS_REVIEW", 0), att.get("FAILED", 0) + att.get("FAILED_RETRYABLE", 0),
                        att.get("SKIPPED", 0), dups, nyc, rate])
        return out

    def snapshot(self) -> dict[str, list[list]]:
        tabs = {name: [COLUMNS] + self._rows(st) for name, st in TABS.items()}
        tabs[INTERVIEW_TAB] = [COLUMNS] + self.interview_rows()
        tabs[STATS_TAB] = [STATS_COLUMNS] + self.daily_stats()
        if self.status:
            tabs["Agent status"] = [["What", "Now"]] + self.status
        return tabs

    # ------------------------------------------------------------------ sinks
    def write_csv(self) -> Path:
        out = data_dir() / "exports"
        for name, rows in self.snapshot().items():
            with open(out / f"{name.replace(' ', '_').replace('&', 'and')}.csv", "w", newline="", encoding="utf-8-sig") as fh:
                csv.writer(fh).writerows(rows)
        return out

    def _client(self):
        if self._gc is not None:
            return self._gc
        path = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE")
        tok = os.environ.get("GOOGLE_OAUTH_TOKEN_FILE")
        if not ((path and Path(path).exists()) or (tok and Path(tok).exists())):
            return None
        import gspread  # lazy import
        from .drive import credentials
        creds = credentials()
        self._gc = gspread.authorize(creds) if creds else gspread.service_account(filename=path)
        return self._gc

    def _sheet(self):
        if self._sh is not None:
            return self._sh
        gc = self._client()
        if gc is None:
            return None
        sid = os.environ.get("GOOGLE_SHEET_ID")
        self._sh = gc.open_by_key(sid) if sid else gc.open(self.name)
        return self._sh

    def _pull_manual_edits(self, sh) -> int:
        """Import Interview status / Notes edited directly in the sheet."""
        n = 0
        for tab in ("Successfully Submitted", INTERVIEW_TAB):
            try:
                ws = sh.worksheet(tab)
            except Exception:
                continue
            values = ws.get_all_values()
            if not values:
                continue
            hdr = values[0]
            try:
                i_id, i_int, i_notes = hdr.index("Application ID"), hdr.index("Interview status"), hdr.index("Notes")
            except ValueError:
                continue
            for row in values[1:]:
                if len(row) <= max(i_id, i_int, i_notes) or not row[i_id].startswith("APP-"):
                    continue
                jid = int(row[i_id][4:])
                cur = self.db.job(jid)
                if cur and ((row[i_int] or None) != cur["interview_status"] or (row[i_notes] or None) != cur["notes"]):
                    if row[i_int] or row[i_notes]:
                        self.db.update_job(jid, interview_status=row[i_int] or None, notes=row[i_notes] or None)
                        n += 1
        return n

    def sync(self) -> dict:
        """Mirror the DB to Google Sheets (or CSV). Never raises."""
        pending = self.db.pending_outbox(10000)
        ids = [r["id"] for r in pending]
        try:
            sh = self._sheet()
        except Exception as e:
            sh = None
            log.warning("Sheets unavailable: %s", e)
            self.db.outbox_failed(ids, str(e))
        if sh is None:
            self.write_csv()
            self.db.outbox_done(ids)
            return {"target": "csv", "path": str(data_dir() / "exports")}
        try:
            from .drive import upload_pdf
            for r in self.db.q("SELECT id, resume_path FROM jobs WHERE resume_path IS NOT NULL AND resume_url IS NULL "
                               "AND status IN ('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN') LIMIT 50"):
                url = upload_pdf(Path(r["resume_path"]))
                if url:
                    self.db.update_job(r["id"], resume_url=url)
            pulled = self._pull_manual_edits(sh)
            existing = {ws.title: ws for ws in sh.worksheets()}
            for name, rows in self.snapshot().items():
                ws = existing.get(name) or sh.add_worksheet(title=name, rows=max(100, len(rows) + 10), cols=len(rows[0]))
                ws.clear()
                ws.update([[_safe(v) for v in row] for row in rows], "A1", value_input_option="USER_ENTERED")
                ws.freeze(rows=1)
            if "Sheet1" in existing and len(existing) > 1:
                try:
                    sh.del_worksheet(existing["Sheet1"])
                except Exception:
                    pass
            self.db.outbox_done(ids)
            self.write_csv()
            return {"target": "sheets", "url": sh.url, "pulled_edits": pulled}
        except Exception as e:
            log.warning("Sheets sync failed (will retry): %s", e)
            self.db.outbox_failed(ids, str(e))
            self.db.log("sheets", f"sync failed: {e}", "warning")
            self.write_csv()
            return {"target": "csv", "error": str(e)}
