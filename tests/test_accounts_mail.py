"""Portal logins (password vault) and the read-only Gmail helpers for verification codes."""
import email
import json
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import pytest


@pytest.fixture
def db(data_dir):
    from job_agent.db import DB
    return DB()


def test_accounts_password_never_in_db(db, data_dir):
    from job_agent.accounts import Accounts, store_kind
    acc, pw, created = Accounts(db).ensure("https://acme.wd5.myworkdayjobs.com/en-US/careers/job/1", "test@example.com")
    assert created and len(pw) >= 16
    assert acc["host"] == "acme.wd5.myworkdayjobs.com" and acc["username"] == "test@example.com"
    # the database holds no password anywhere
    dump = json.dumps([dict(r) for r in db.q("SELECT * FROM accounts")])
    assert pw not in dump
    assert "local file" in store_kind()  # no OS keyring in CI -> owner-only file under data/secrets
    assert pw in (data_dir / "secrets" / "portal_passwords.json").read_text()
    # reused, not recreated
    acc2, pw2, created2 = Accounts(db).ensure("https://acme.wd5.myworkdayjobs.com/other", "test@example.com")
    assert not created2 and pw2 == pw and acc2["id"] == acc["id"]
    assert Accounts(db).reveal(acc["id"]) == pw


def test_accounts_record_and_delete(db):
    from job_agent.accounts import Accounts, get_password
    a = Accounts(db).record("https://jobs.example.icims.com/", "me@example.com", "S3cret!pw")
    assert Accounts(db).reveal(a["id"]) == "S3cret!pw"
    a2 = Accounts(db).record("https://jobs.example.icims.com/login", "me@example.com", "New!pw22")
    assert a2["id"] == a["id"] and Accounts(db).reveal(a["id"]) == "New!pw22"
    Accounts(db).delete(a["id"])
    assert Accounts(db).list() == [] and get_password("jobs.example.icims.com", "me@example.com") is None


def test_sheet_shows_username_not_password(db):
    from zoneinfo import ZoneInfo
    from job_agent.accounts import Accounts
    from job_agent.tracking.sheets import COLUMNS, job_row
    db.x("INSERT INTO jobs(company, title, status, first_seen_at, updated_at, url, source, source_job_id, last_seen_at) "
         "VALUES('Acme','SWE','SUBMITTED_CONFIRMED','2026-12-01T00:00:00+00:00','2026-12-01T00:00:00+00:00','https://x','t','1','2026-12-01T00:00:00+00:00')")
    jid = db.one("SELECT id FROM jobs")[0]
    _, pw, _ = Accounts(db).ensure("https://acme.wd5.myworkdayjobs.com/careers", "test@example.com", job_id=jid)
    from job_agent.tracking.sheets import ACC_COLS
    r = db.one(f"SELECT jobs.*, NULL AS score_match, {ACC_COLS} FROM jobs LEFT JOIN accounts acc ON acc.id=jobs.account_id")
    row = job_row(r, ZoneInfo("America/New_York"))
    assert len(row) == len(COLUMNS)
    assert "test@example.com" in row[-1] and "myworkdayjobs.com" in row[-1]
    assert pw not in json.dumps(row)


def test_dashboard_accounts_api(db):
    from fastapi.testclient import TestClient
    from job_agent.pipeline import Pipeline
    from job_agent.web.app import create_app
    c = TestClient(create_app(Pipeline(db=db)))
    r = c.post("/api/accounts", json={"portal_url": "https://jobs.example.icims.com/", "username": "u@example.com",
                                      "password": "Pw!12345678"})
    assert r.status_code == 200
    lst = c.get("/api/accounts").json()
    assert lst["accounts"][0]["username"] == "u@example.com" and "Pw!12345678" not in json.dumps(lst)
    aid = lst["accounts"][0]["id"]
    assert c.post(f"/api/accounts/{aid}/reveal").json()["password"] == "Pw!12345678"
    assert c.delete(f"/api/accounts/{aid}").status_code == 200


# ---------------------------------------------------------------- Gmail parsing
def _mail(sender, subject, body, html=None):
    m = MIMEMultipart("alternative")
    m["From"], m["Subject"] = sender, subject
    m.attach(MIMEText(body, "plain"))
    if html:
        m.attach(MIMEText(html, "html"))
    return email.message_from_bytes(m.as_bytes())


@pytest.mark.parametrize("subject,body,code", [
    ("Security code for your application to Acme",
     "Hi Test,\nCopy and paste this code into the security code field on your application:\n\nXf3kP9aQ\n\n"
     "This code expires in 30 minutes.", "Xf3kP9aQ"),
    ("Your verification code", "Your verification code is 482913. It expires in 10 minutes.", "482913"),
    ("Verify your email", "Enter the following one-time code: AB12CD", "AB12CD"),
    ("Thanks for applying", "We received your application for 2026 roles. Our team will review it.", None),
])
def test_extract_code(subject, body, code):
    from job_agent.mailbox import extract_code
    assert extract_code(body, subject) == code


def test_relevance_and_link():
    from job_agent.mailbox import extract_link, message_text, relevant, sender_domains
    doms = sender_domains("https://job-boards.greenhouse.io/embed/job_app?for=acme&token=1")
    assert "greenhouse-mail.io" in doms
    assert relevant("Acme <no-reply@us.greenhouse-mail.io>", "Security code", "", doms, "Acme")
    assert not relevant("Bank <alerts@mybank.com>", "Your code 123456", "", doms, "Acme")
    assert relevant("Talent <jobs@acme.com>", "Acme: confirm your email", "", doms, "Acme")
    msg = _mail("x@myworkday.com", "Verify your account", "Click below",
                '<a href="https://evil.example.com/verify?x=1">x</a><a href="https://acme.wd5.myworkday.com/verify?token=abc&amp;y=2">Verify</a>')
    text, links = message_text(msg)
    assert extract_link(links, sender_domains("https://acme.wd5.myworkdayjobs.com/careers")) == \
        "https://acme.wd5.myworkday.com/verify?token=abc&y=2"


class FakeMailbox:
    """Mailbox with canned messages instead of the Gmail API."""
    ok = True

    def __init__(self, msgs):
        self.msgs = msgs  # list of (message, received)

    def search_ids(self, q, limit=10):
        return [str(i) for i in range(len(self.msgs))]

    def get(self, mid):
        return self.msgs[int(mid)]


def test_find_verification_only_after_start_and_from_site():
    from job_agent.mailbox import Mailbox
    now = datetime.now(timezone.utc)
    old = _mail("no-reply@us.greenhouse-mail.io", "Security code for your application to Acme", "code: OLD1234x")
    other = _mail("alerts@mybank.com", "Your code", "Your verification code is 999999")
    good = _mail("no-reply@us.greenhouse-mail.io", "Security code for your application to Acme",
                 "Copy and paste this code into the security code field on your application: Ne5wC0de")
    mb = Mailbox.__new__(Mailbox)
    fake = FakeMailbox([(old, now - timedelta(hours=2)), (other, now), (good, now)])
    mb.search_ids, mb.get = fake.search_ids, fake.get
    hit = mb.find_verification(site="https://job-boards.greenhouse.io/embed/job_app?for=acme", company="Acme",
                               since=now - timedelta(minutes=1))
    assert hit["code"] == "Ne5wC0de" and hit["from"] == "us.greenhouse-mail.io"


def test_gmail_not_connected_without_scope(tmp_path, monkeypatch):
    from job_agent import mailbox
    tok = tmp_path / "tok.json"
    tok.write_text(json.dumps({"token": "x", "refresh_token": "y", "client_id": "c", "client_secret": "s",
                               "scopes": ["https://www.googleapis.com/auth/spreadsheets"]}))
    monkeypatch.setenv("GOOGLE_OAUTH_TOKEN_FILE", str(tok))
    assert not mailbox.available()
    tok.write_text(json.dumps({"token": "x", "refresh_token": "y", "client_id": "c", "client_secret": "s",
                               "scopes": ["https://www.googleapis.com/auth/spreadsheets", mailbox.GMAIL_SCOPE]}))
    assert mailbox.available()


def test_possibly_submitted_guard(db):
    from job_agent.models import JobStatus
    db.x("INSERT INTO jobs(company, title, status, first_seen_at, updated_at, last_seen_at, url, source, source_job_id) "
         "VALUES('Acme','SWE','QUALIFIED','2026-12-01','2026-12-01','2026-12-01','https://x','t','2')")
    jid = db.one("SELECT max(id) FROM jobs")[0]
    a = db.start_attempt(jid, "live")
    db.mark_submit_clicked(a)
    db.finish_attempt(a, JobStatus.BLOCKED, "CAPTCHA challenge after submit")
    assert not db.possibly_submitted(jid)  # the CAPTCHA stopped it: retry is fine
    a2 = db.start_attempt(jid, "live")
    db.mark_submit_clicked(a2)
    db.finish_attempt(a2, JobStatus.SUBMISSION_UNCERTAIN, "no confirmation")
    assert db.possibly_submitted(jid)


def test_portal_mail_ambiguous_only_when_two_workers_wait_on_same_portal():
    import threading
    from job_agent import mailbox as mb
    doms = ["greenhouse-mail.io"]
    assert mb.relevant("no-reply@greenhouse-mail.io", "Security code", "code 123456", doms, "Acme")
    other = threading.Event(); done = threading.Event()

    def wait_other():
        mb._waiting("Beta", tuple(doms)); other.set(); done.wait(5); mb._waiting(None)
    t = threading.Thread(target=wait_other); t.start(); other.wait(5)
    try:
        assert not mb.relevant("no-reply@greenhouse-mail.io", "Security code", "code 123456", doms, "Acme")
        assert mb.relevant("no-reply@greenhouse-mail.io", "Security code for Acme", "code 123456", doms, "Acme")
    finally:
        done.set(); t.join()


def test_code_of_the_page_length_wins():
    from job_agent.mailbox import extract_code
    body = "Your request REF12 was received. Copy and paste this code into the security code field: Ab3dE7gH"
    assert extract_code(body, "Security code for your application", want_len=8) == "Ab3dE7gH"
