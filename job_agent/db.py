"""SQLite persistence (WAL). SQLite is the source of truth; Sheets is a mirror."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from .config import data_dir
from .models import JobStatus, RawJob, utcnow

SCHEMA = [
    # v1
    """
    CREATE TABLE IF NOT EXISTS jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT NOT NULL,
        source_job_id TEXT NOT NULL,
        company TEXT NOT NULL,
        title TEXT NOT NULL,
        location TEXT DEFAULT '',
        description TEXT DEFAULT '',
        url TEXT NOT NULL,
        apply_url TEXT DEFAULT '',
        ats TEXT, ats_company TEXT, ats_job_id TEXT,
        posted_at TEXT,
        first_seen_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL,
        workplace_type TEXT, employment_type TEXT, salary TEXT, department TEXT,
        seniority TEXT,
        recruiter_contact TEXT,
        status TEXT NOT NULL DEFAULT 'DISCOVERED',
        score REAL, score_detail TEXT,
        geo_priority INTEGER, geo_label TEXT,
        duplicate_of INTEGER,
        sources TEXT DEFAULT '[]',
        resume_version TEXT, cover_letter_generated INTEGER DEFAULT 0,
        blocker TEXT, attempts INTEGER DEFAULT 0,
        confirmation TEXT, applied_at TEXT,
        interview_status TEXT, notes TEXT,
        updated_at TEXT NOT NULL,
        extra TEXT DEFAULT '{}',
        UNIQUE(source, source_job_id)
    );
    CREATE INDEX IF NOT EXISTS ix_jobs_status ON jobs(status);
    CREATE TABLE IF NOT EXISTS dedupe_keys (key TEXT PRIMARY KEY, job_id INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS attempts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id INTEGER NOT NULL,
        mode TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        status TEXT NOT NULL,
        reason TEXT,
        questions TEXT DEFAULT '[]',
        fields TEXT DEFAULT '[]',
        submit_clicked INTEGER DEFAULT 0,
        confirmation TEXT,
        screenshot TEXT
    );
    CREATE TABLE IF NOT EXISTS outbox (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,
        ref_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL,
        sent_at TEXT,
        tries INTEGER DEFAULT 0,
        last_error TEXT
    );
    CREATE INDEX IF NOT EXISTS ix_outbox_pending ON outbox(sent_at);
    CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS geocache (query TEXT PRIMARY KEY, lat REAL, lon REAL, label TEXT, created_at TEXT);
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, level TEXT, kind TEXT, message TEXT, job_id INTEGER
    );
    CREATE TABLE IF NOT EXISTS source_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, started_at TEXT, finished_at TEXT,
        ok INTEGER, found INTEGER, new INTEGER, error TEXT
    );
    """,
    # v2: tailored resume per application
    """
    ALTER TABLE jobs ADD COLUMN resume_path TEXT;
    ALTER TABLE jobs ADD COLUMN resume_url TEXT;
    """,
    # v3: how each application was produced, and what the candidate needs to do
    """
    ALTER TABLE jobs ADD COLUMN application_mode TEXT;
    ALTER TABLE jobs ADD COLUMN provenance TEXT;
    ALTER TABLE jobs ADD COLUMN intervention TEXT;
    """,
    # v4: candidate accounts on employer portals (passwords live in the OS credential store)
    """
    CREATE TABLE IF NOT EXISTS accounts (
        id INTEGER PRIMARY KEY, host TEXT NOT NULL, portal_url TEXT, username TEXT NOT NULL,
        created_at TEXT, last_used_at TEXT, status TEXT, note TEXT, UNIQUE(host, username));
    ALTER TABLE jobs ADD COLUMN account_id INTEGER;
    """,
    # v5: resume match score (quick + Claude deep match) and the candidate's interview history
    """
    ALTER TABLE jobs ADD COLUMN match_score REAL;
    ALTER TABLE jobs ADD COLUMN match_detail TEXT;
    CREATE TABLE IF NOT EXISTS interviews (
        id INTEGER PRIMARY KEY, company TEXT NOT NULL, role TEXT, stage TEXT, outcome TEXT, interview_date TEXT,
        notes TEXT, job_id INTEGER, created_at TEXT);
    CREATE INDEX IF NOT EXISTS idx_jobs_match ON jobs(match_score);
    """,
    # v6: retry-later time, and items parked once the day's "needs you" allowance is used
    """
    ALTER TABLE jobs ADD COLUMN not_before TEXT;
    ALTER TABLE jobs ADD COLUMN parked_status TEXT;
    """,
    # v7: claims - one browser per application, across threads and processes
    """
    CREATE TABLE IF NOT EXISTS claims (key TEXT PRIMARY KEY, job_id INTEGER NOT NULL, owner TEXT, at TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS idx_claims_job ON claims(job_id);
    """,
    # v8: the site each attempt ran on (a job can move to another of the employer's forms)
    """
    ALTER TABLE attempts ADD COLUMN ats TEXT;
    UPDATE attempts SET ats=(SELECT ats FROM jobs WHERE jobs.id=attempts.job_id);
    """,
]


def iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class DB:
    def __init__(self, path: Path | str | None = None):
        self.path = str(path or (data_dir() / "job_agent.db"))
        self._local = threading.local()
        self._write_lock = threading.RLock()
        self._migrate()

    @property
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("PRAGMA foreign_keys=ON")
            self._local.conn = c
        return c

    def _migrate(self) -> None:
        c = self.conn
        c.execute("CREATE TABLE IF NOT EXISTS schema_version (v INTEGER)")
        row = c.execute("SELECT v FROM schema_version").fetchone()
        v = row[0] if row else 0
        for i, sql in enumerate(SCHEMA[v:], start=v + 1):
            c.executescript(sql)
            c.execute("DELETE FROM schema_version")
            c.execute("INSERT INTO schema_version VALUES (?)", (i,))
        c.commit()

    # ------------------------------------------------------------ helpers
    def q(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, tuple(args)).fetchall()

    def one(self, sql: str, args: Iterable[Any] = ()) -> Optional[sqlite3.Row]:
        return self.conn.execute(sql, tuple(args)).fetchone()

    def x(self, sql: str, args: Iterable[Any] = ()) -> int:
        with self._write_lock:
            cur = self.conn.execute(sql, tuple(args))
            self.conn.commit()
            return cur.lastrowid

    def xn(self, sql: str, args: Iterable[Any] = ()) -> int:
        """Run an UPDATE/DELETE and return how many rows it changed."""
        with self._write_lock:
            cur = self.conn.execute(sql, tuple(args))
            self.conn.commit()
            return cur.rowcount

    # ------------------------------------------------------------ claims
    CLAIM_TTL_MINUTES = 45  # a claim older than this belongs to a crashed run

    def claim_keys(self, job) -> list[str]:
        """Every identity of a posting: its row, the ATS requisition, its apply URL, and company+title, so the
        same role found on two boards can't be opened twice at once."""
        from .models import canonical_url, fuzzy_key
        keys = [f"job:{job['id']}"]
        if job["ats"] and job["ats_company"] and job["ats_job_id"]:
            keys.append(f"ats:{job['ats']}:{job['ats_company'].lower()}:{job['ats_job_id']}")
        if job["apply_url"]:
            keys.append("url:" + canonical_url(job["apply_url"]))
        keys.append("role:" + fuzzy_key(job["company"] or "", job["title"] or "", ""))
        return keys

    def claim(self, job, owner: str = "") -> bool:
        """Atomically reserve a posting before a browser opens it. False when any identity of it is already
        being worked on (by this process or another)."""
        keys = self.claim_keys(job)
        stale = iso(utcnow() - timedelta(minutes=self.CLAIM_TTL_MINUTES))
        with self._write_lock:
            c = self.conn
            try:
                c.execute("BEGIN IMMEDIATE")
                c.execute("DELETE FROM claims WHERE at < ?", (stale,))
                marks = ",".join("?" * len(keys))
                held = c.execute(f"SELECT job_id FROM claims WHERE key IN ({marks}) AND job_id != ?",
                                 (*keys, job["id"])).fetchone()
                if held:
                    c.execute("ROLLBACK")
                    return False
                now = iso(utcnow())
                c.executemany("INSERT OR REPLACE INTO claims(key, job_id, owner, at) VALUES(?,?,?,?)",
                              [(k, job["id"], owner, now) for k in keys])
                c.execute("COMMIT")
                return True
            except Exception:
                try:
                    c.execute("ROLLBACK")
                except Exception:
                    pass
                raise

    def release(self, job_id: int) -> None:
        self.xn("DELETE FROM claims WHERE job_id=?", (job_id,))

    # ------------------------------------------------------------ state
    def get_state(self, key: str, default: Any = None) -> Any:
        r = self.one("SELECT value FROM state WHERE key=?", (key,))
        return json.loads(r[0]) if r else default

    def set_state(self, key: str, value: Any) -> None:
        self.x("INSERT INTO state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, json.dumps(value)))

    def log(self, kind: str, message: str, level: str = "info", job_id: int | None = None) -> None:
        self.x("INSERT INTO events(ts,level,kind,message,job_id) VALUES(?,?,?,?,?)",
               (iso(utcnow()), level, kind, message[:2000], job_id))

    # ------------------------------------------------------------ jobs
    def upsert_job(self, raw: RawJob) -> tuple[int, bool]:
        """Insert or refresh a job. Returns (job_id, is_new). Cross-source duplicates
        are linked through dedupe_keys: the new row gets duplicate_of = canonical id."""
        now = iso(utcnow())
        with self._write_lock:
            c = self.conn
            existing = c.execute("SELECT id FROM jobs WHERE source=? AND source_job_id=?",
                                 (raw.source, raw.source_job_id)).fetchone()
            if existing:
                c.execute(
                    "UPDATE jobs SET last_seen_at=?, title=?, location=?, description=CASE WHEN length(?)>0 THEN ? ELSE description END,"
                    " posted_at=COALESCE(posted_at, ?), apply_url=CASE WHEN length(?)>0 THEN ? ELSE apply_url END WHERE id=?",
                    (now, raw.title, raw.location, raw.description, raw.description, iso(raw.posted_at),
                     raw.apply_url, raw.apply_url, existing[0]))
                c.commit()
                return existing[0], False

            keys = raw.dedupe_keys()
            canonical = None
            for k in keys:
                r = c.execute("SELECT job_id FROM dedupe_keys WHERE key=?", (k,)).fetchone()
                if r:
                    canonical = r[0]
                    break
            cur = c.execute(
                """INSERT INTO jobs(source,source_job_id,company,title,location,description,url,apply_url,ats,ats_company,
                ats_job_id,posted_at,first_seen_at,last_seen_at,workplace_type,employment_type,salary,department,
                recruiter_contact,status,duplicate_of,sources,updated_at,extra)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (raw.source, raw.source_job_id, raw.company, raw.title, raw.location, raw.description, raw.url,
                 raw.apply_url, raw.ats, raw.ats_company, raw.ats_job_id, iso(raw.posted_at), now, now,
                 raw.workplace_type, raw.employment_type, raw.salary, raw.department, raw.recruiter_contact,
                 JobStatus.DUPLICATE.value if canonical else JobStatus.DISCOVERED.value, canonical,
                 json.dumps([raw.source]), now, json.dumps(raw.extra, default=str)))
            jid = cur.lastrowid
            for k in keys:
                c.execute("INSERT OR IGNORE INTO dedupe_keys(key, job_id) VALUES(?,?)", (k, canonical or jid))
            if canonical:
                row = c.execute("SELECT sources, ats FROM jobs WHERE id=?", (canonical,)).fetchone()
                srcs = json.loads(row["sources"] or "[]")
                if raw.source not in srcs:
                    srcs.append(raw.source)
                c.execute("UPDATE jobs SET sources=? WHERE id=?", (json.dumps(srcs), canonical))
                # Prefer the employer's own ATS posting as the canonical record.
                if raw.ats and not row["ats"]:
                    self._promote(c, new_id=jid, old_id=canonical)
            c.commit()
            return jid, canonical is None

    def _promote(self, c: sqlite3.Connection, new_id: int, old_id: int) -> None:
        old = c.execute("SELECT status, sources FROM jobs WHERE id=?", (old_id,)).fetchone()
        if old["status"] not in (JobStatus.DISCOVERED.value, JobStatus.QUALIFIED.value,
                                 JobStatus.UNSUPPORTED.value, JobStatus.REJECTED.value):
            return  # already being worked or applied; keep it canonical
        c.execute("UPDATE jobs SET duplicate_of=?, status='DUPLICATE' WHERE (id=? OR duplicate_of=?) AND id<>?",
                  (new_id, old_id, old_id, new_id))
        c.execute("UPDATE jobs SET duplicate_of=NULL, status='DISCOVERED', sources=? WHERE id=?",
                  (old["sources"], new_id))
        c.execute("UPDATE dedupe_keys SET job_id=? WHERE job_id=?", (new_id, old_id))

    def update_job(self, job_id: int, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = iso(utcnow())
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = [json.dumps(v) if isinstance(v, (dict, list)) else v for v in fields.values()]
        self.x(f"UPDATE jobs SET {cols} WHERE id=?", (*vals, job_id))

    def job(self, job_id: int) -> Optional[sqlite3.Row]:
        return self.one("SELECT * FROM jobs WHERE id=?", (job_id,))

    def already_applied(self, company: str, title: str, ats_key: Optional[str]) -> bool:
        """True if this requisition (or same company+title) was already submitted or is uncertain."""
        if ats_key:
            r = self.one("SELECT j.status FROM dedupe_keys d JOIN jobs j ON j.id=d.job_id WHERE d.key=?"
                         " AND j.status IN ('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN','IN_PROGRESS')", (ats_key,))
            if r:
                return True
        from .models import role_key
        want = role_key(company, title)
        for r in self.q("SELECT company, title FROM jobs WHERE lower(trim(company))=lower(trim(?))"
                        " AND status IN ('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN')", (company,)):
            if role_key(r["company"], r["title"]) == want:
                return True  # never the same role twice, however it was re-posted
        return False

    def possibly_submitted(self, job_id: int) -> bool:
        """A live attempt clicked submit and did not end in a state that proves it was NOT submitted
        (CAPTCHA or validation errors keep the form from going through)."""
        r = self.one("SELECT 1 FROM attempts WHERE job_id=? AND mode='live' AND submit_clicked=1 AND "
                     "status IN ('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN','IN_PROGRESS') LIMIT 1", (job_id,))
        return r is not None

    # ------------------------------------------------------------ attempts
    def start_attempt(self, job_id: int, mode: str) -> int:
        aid = self.x("INSERT INTO attempts(job_id,mode,started_at,status,ats) VALUES(?,?,?,?,"
                     "(SELECT ats FROM jobs WHERE id=?))", (job_id, mode, iso(utcnow()), JobStatus.IN_PROGRESS.value, job_id))
        self.x("UPDATE jobs SET attempts=attempts+1, status=?, updated_at=? WHERE id=?",
               (JobStatus.IN_PROGRESS.value, iso(utcnow()), job_id))
        return aid

    def mark_submit_clicked(self, attempt_id: int) -> None:
        """Durable marker written BEFORE clicking submit (crash safety)."""
        self.x("UPDATE attempts SET submit_clicked=1 WHERE id=?", (attempt_id,))

    def finish_attempt(self, attempt_id: int, status: JobStatus, reason: str = "", questions: list | None = None,
                       fields: list | None = None, confirmation: str | None = None, screenshot: str | None = None) -> None:
        self.x("UPDATE attempts SET finished_at=?, status=?, reason=?, questions=?, fields=?, confirmation=?, screenshot=?"
               " WHERE id=?", (iso(utcnow()), status.value, reason, json.dumps(questions or []),
                               json.dumps(fields or [], default=str), confirmation, screenshot, attempt_id))

    def recover_interrupted(self, older_than_minutes: int = 0) -> int:
        """After a crash: attempts that clicked submit become UNCERTAIN (never blindly retried);
        attempts that never clicked submit go back to the queue. older_than_minutes > 0 only touches attempts
        that have been open that long (a hung browser while the agent keeps running)."""
        n = 0
        cut = iso(utcnow() - timedelta(minutes=older_than_minutes)) if older_than_minutes else "9999"
        for a in self.q("SELECT id, job_id, submit_clicked FROM attempts WHERE finished_at IS NULL AND started_at < ?",
                        (cut,)):
            if a["submit_clicked"]:
                self.finish_attempt(a["id"], JobStatus.SUBMISSION_UNCERTAIN, "process stopped after submit click")
                self.update_job(a["job_id"], status=JobStatus.SUBMISSION_UNCERTAIN.value,
                                blocker="Interrupted after submit; verify manually")
            else:
                self.finish_attempt(a["id"], JobStatus.FAILED_RETRYABLE, "process stopped before submit")
                self.update_job(a["job_id"], status=JobStatus.QUALIFIED.value)
            n += 1
        return n

    # ------------------------------------------------------------ outbox
    def enqueue(self, kind: str, ref_id: str, payload: dict) -> None:
        self.x("INSERT INTO outbox(kind,ref_id,payload,created_at) VALUES(?,?,?,?)",
               (kind, ref_id, json.dumps(payload, default=str), iso(utcnow())))

    def pending_outbox(self, limit: int = 200) -> list[sqlite3.Row]:
        return self.q("SELECT * FROM outbox WHERE sent_at IS NULL ORDER BY id LIMIT ?", (limit,))

    def outbox_done(self, ids: list[int]) -> None:
        if ids:
            self.x(f"UPDATE outbox SET sent_at=? WHERE id IN ({','.join('?' * len(ids))})", (iso(utcnow()), *ids))

    def outbox_failed(self, ids: list[int], err: str) -> None:
        if ids:
            self.x(f"UPDATE outbox SET tries=tries+1, last_error=? WHERE id IN ({','.join('?' * len(ids))})",
                   (err[:500], *ids))

    # ------------------------------------------------------------ stats
    def count_today(self, statuses: tuple[str, ...], tz_offset_hours: float = 0) -> int:
        start = day_start_utc(tz_offset_hours)
        return self.one(
            f"SELECT count(*) FROM jobs WHERE applied_at >= ? AND status IN ({','.join('?' * len(statuses))})",
            (iso(start), *statuses))[0]


def day_start_utc(tz_offset_hours: float = 0) -> datetime:
    now_local = utcnow() + timedelta(hours=tz_offset_hours)
    start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    return start_local - timedelta(hours=tz_offset_hours)
