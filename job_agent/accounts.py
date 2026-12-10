"""Candidate accounts on employer career portals (Workday, iCIMS, Taleo, SuccessFactors ...).

Some employers require a candidate account before you can apply. When a submitter creates one,
it is recorded here so the candidate can sign in later to check status:

* the password goes to the operating system's credential store (Windows Credential Manager,
  macOS Keychain, Secret Service on Linux) via `keyring`, under the service name
  "JobAgent:<portal host>". It never goes to the database, the logs or Google Sheets.
* the database keeps only the portal, username and which applications used it.
* if no OS credential store is available (headless Linux), passwords go to
  data/secrets/portal_passwords.json with owner-only permissions, and the dashboard says so.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import string
from typing import Optional
from urllib.parse import urlparse

from .config import data_dir
from .db import iso
from .models import utcnow

log = logging.getLogger("job_agent.accounts")
SERVICE_PREFIX = "JobAgent:"


def _keyring():
    try:
        import keyring
        from keyring.backends import fail
        kr = keyring.get_keyring()
        if isinstance(kr, fail.Keyring) or "fail" in type(kr).__module__:
            return None
        return keyring
    except Exception:
        return None


def store_kind() -> str:
    kr = _keyring()
    return type(kr.get_keyring()).__name__ if kr else "local file (no OS credential store found)"


def _fallback_path():
    d = data_dir() / "secrets"
    d.mkdir(exist_ok=True)
    return d / "portal_passwords.json"


def _fallback_load() -> dict:
    try:
        return json.loads(_fallback_path().read_text(encoding="utf-8"))
    except Exception:
        return {}


def _fallback_save(d: dict) -> None:
    p = _fallback_path()
    p.write_text(json.dumps(d, indent=1), encoding="utf-8")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def host_of(url: str) -> str:
    return (urlparse(url).hostname or url).lower()


def generate_password(n: int = 20) -> str:
    """Strong password that satisfies typical portal rules (upper, lower, digit, symbol)."""
    alpha = string.ascii_letters + string.digits
    while True:
        core = [secrets.choice(alpha) for _ in range(n - 2)] + [secrets.choice("!@#$%*-_?"), secrets.choice(string.digits)]
        secrets.SystemRandom().shuffle(core)
        pw = "".join(core)
        if any(c.islower() for c in pw) and any(c.isupper() for c in pw) and any(c.isdigit() for c in pw):
            return pw


def set_password(host: str, username: str, password: str) -> None:
    kr = _keyring()
    if kr:
        kr.set_password(SERVICE_PREFIX + host, username, password)
        return
    d = _fallback_load()
    d[f"{host}|{username}"] = password
    _fallback_save(d)


def get_password(host: str, username: str) -> Optional[str]:
    kr = _keyring()
    if kr:
        return kr.get_password(SERVICE_PREFIX + host, username)
    return _fallback_load().get(f"{host}|{username}")


def delete_password(host: str, username: str) -> None:
    kr = _keyring()
    if kr:
        try:
            kr.delete_password(SERVICE_PREFIX + host, username)
        except Exception:
            pass
        return
    d = _fallback_load()
    d.pop(f"{host}|{username}", None)
    _fallback_save(d)


class Accounts:
    def __init__(self, db):
        self.db = db

    def get(self, portal_url: str) -> Optional[dict]:
        r = self.db.one("SELECT * FROM accounts WHERE host=? ORDER BY id DESC LIMIT 1", (host_of(portal_url),))
        return dict(r) if r else None

    def ensure(self, portal_url: str, username: str, job_id: Optional[int] = None) -> tuple[dict, str, bool]:
        """Existing account for this portal, or a new record with a fresh password.
        Returns (account, password, created). The caller registers on the portal with these."""
        host = host_of(portal_url)
        acc = self.get(portal_url)
        if acc and acc["username"] == username:
            pw = get_password(host, username)
            if pw:
                self.touch(acc["id"], job_id)
                return acc, pw, False
        pw = generate_password()
        set_password(host, username, pw)
        aid = self.db.x("INSERT INTO accounts(host, portal_url, username, created_at, last_used_at, status) VALUES(?,?,?,?,?,?)",
                        (host, portal_url, username, iso(utcnow()), iso(utcnow()), "created"))
        if job_id:
            self.db.update_job(job_id, account_id=aid)
        self.db.log("account", f"saved login for {host} ({username})", job_id=job_id)
        return dict(self.db.one("SELECT * FROM accounts WHERE id=?", (aid,))), pw, True

    def record(self, portal_url: str, username: str, password: str, job_id: Optional[int] = None,
               status: str = "active") -> dict:
        """Store a login (e.g. one the candidate already had, entered in the dashboard)."""
        host = host_of(portal_url)
        set_password(host, username, password)
        r = self.db.one("SELECT id FROM accounts WHERE host=? AND username=?", (host, username))
        if r:
            self.db.x("UPDATE accounts SET portal_url=?, status=?, last_used_at=? WHERE id=?",
                      (portal_url, status, iso(utcnow()), r[0]))
            aid = r[0]
        else:
            aid = self.db.x("INSERT INTO accounts(host, portal_url, username, created_at, last_used_at, status) VALUES(?,?,?,?,?,?)",
                            (host, portal_url, username, iso(utcnow()), iso(utcnow()), status))
        if job_id:
            self.db.update_job(job_id, account_id=aid)
        return dict(self.db.one("SELECT * FROM accounts WHERE id=?", (aid,)))

    def touch(self, account_id: int, job_id: Optional[int] = None) -> None:
        self.db.x("UPDATE accounts SET last_used_at=? WHERE id=?", (iso(utcnow()), account_id))
        if job_id:
            self.db.update_job(job_id, account_id=account_id)

    def delete(self, account_id: int) -> None:
        r = self.db.one("SELECT host, username FROM accounts WHERE id=?", (account_id,))
        if not r:
            return
        delete_password(r["host"], r["username"])
        self.db.x("UPDATE jobs SET account_id=NULL WHERE account_id=?", (account_id,))
        self.db.x("DELETE FROM accounts WHERE id=?", (account_id,))

    def set_status(self, account_id: int, status: str) -> None:
        self.db.x("UPDATE accounts SET status=? WHERE id=?", (status, account_id))

    def list(self) -> list[dict]:
        out = []
        for r in self.db.q("SELECT a.*, (SELECT count(*) FROM jobs j WHERE j.account_id=a.id) AS applications, "
                           "(SELECT group_concat(company, ', ') FROM (SELECT DISTINCT company FROM jobs j "
                           " WHERE j.account_id=a.id)) AS companies FROM accounts a ORDER BY a.last_used_at DESC"):
            out.append(dict(r))
        return out

    def reveal(self, account_id: int) -> Optional[str]:
        r = self.db.one("SELECT host, username FROM accounts WHERE id=?", (account_id,))
        return get_password(r["host"], r["username"]) if r else None
