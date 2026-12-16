"""Read-only access to the candidate's Gmail, for two narrow jobs:

1. Verification codes and links that an application portal emails during an application
   (e.g. Greenhouse's "security code", Workday account activation). A code is only taken
   from a message that arrived after the application started AND comes from the portal being
   applied to (or names that employer), and it is only typed into that same site.
2. Job-alert emails as a discovery source (see sources/aggregators.py, EmailAlerts).

It uses the same Google sign-in as the Sheet (`python -m job_agent google-login`) with the
gmail.readonly scope: the app can never send, delete or change mail. Message contents and
codes are never written to the logs, the database or the Sheet; only "used a code from
<sender domain>" is recorded.
"""
from __future__ import annotations

import base64
import email
import html as htmllib
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urlparse

log = logging.getLogger("job_agent.mailbox")
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
API = "https://gmail.googleapis.com/gmail/v1/users/me"

# Portals that send mail from a domain other than the one you apply on.
MAIL_DOMAINS = {
    "greenhouse.io": ["greenhouse-mail.io", "greenhouse.io"],
    "lever.co": ["hire.lever.co", "lever.co"],
    "ashbyhq.com": ["ashbyhq.com"],
    "myworkdayjobs.com": ["myworkday.com", "workday.com", "myworkdayjobs.com"],
    "myworkdaysite.com": ["myworkday.com", "workday.com"],
    "icims.com": ["icims.com"],
    "smartrecruiters.com": ["smartrecruiters.com"],
    "workable.com": ["workablemail.com", "workable.com"],
    "taleo.net": ["taleo.net", "oracle.com"],
    "successfactors.com": ["successfactors.com", "sap.com"],
    "jobvite.com": ["jobvite.com"],
}
CODE_WORDS = re.compile(r"(security|verification|verify|confirmation|one[- ]time|access|login|sign[- ]in|passcode|"
                        r"authentication)\s*(code|pin)|\bcode\b|\bOTP\b|passcode", re.I)
NOT_CODES = {"security", "verification", "application", "confirmation", "password", "account", "please",
             "below", "paste", "enter", "field", "expires", "minutes", "copy", "this", "your", "code", "http", "https"}
RECEIPT = re.compile(r"thank(s| you) for (applying|your application|your interest in|submitting)|application (was |has been )?"
                     r"(received|submitted)|we('ve| have) received your application|received your application|"
                     r"your application (to|for) .{0,80} (is|was) (complete|received|submitted)", re.I)
LINK_WORDS = re.compile(r"verif|confirm|activat|validat|magic|sign[-_]?in|login|token=", re.I)


def base_domain(host: str) -> str:
    parts = (host or "").lower().strip(".").split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host.lower()


def sender_domains(site_url_or_host: str) -> list[str]:
    host = urlparse(site_url_or_host).hostname if "//" in site_url_or_host else site_url_or_host
    bd = base_domain(host or "")
    return MAIL_DOMAINS.get(bd, [bd])


# ---------------------------------------------------------------- credentials
def _token_file() -> Optional[Path]:
    tok = os.environ.get("GOOGLE_OAUTH_TOKEN_FILE")
    return Path(tok) if tok and Path(tok).exists() else None


def credentials():
    """OAuth credentials if the saved Google sign-in includes Gmail read access, else None."""
    tf = _token_file()
    if not tf:
        return None
    try:
        from google.oauth2.credentials import Credentials
        creds = Credentials.from_authorized_user_file(str(tf))
        if GMAIL_SCOPE not in (creds.scopes or []):
            return None
        return Credentials.from_authorized_user_file(str(tf), [GMAIL_SCOPE])
    except Exception as e:
        log.info("gmail credentials unavailable: %s", type(e).__name__)
        return None


def available() -> bool:
    return credentials() is not None


# ---------------------------------------------------------------- parsing (pure, tested)
def _b64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def message_text(msg: email.message.Message) -> tuple[str, list[str]]:
    """Plain text and the list of links of an email."""
    text, html, links = "", "", []
    for part in msg.walk():
        if part.get_filename():
            continue
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            continue
        payload = part.get_payload(decode=True) or b""
        body = payload.decode(part.get_content_charset() or "utf-8", "replace")
        if ctype == "text/plain" and not text:
            text = body
        elif ctype == "text/html" and not html:
            html = body
    if html:
        links += [htmllib.unescape(u) for u in re.findall(r'href=["\']([^"\']+)["\']', html, re.I)]
        if not text:
            t = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
            t = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|h\d|li)>", "\n", t)
            text = htmllib.unescape(re.sub(r"<[^>]+>", " ", t))
    links += re.findall(r"https?://[^\s<>\"')\]]+", text)
    seen, out = set(), []
    for u in links:
        if u.startswith("http") and u not in seen:
            seen.add(u)
            out.append(u)
    return text, out


def extract_code(text: str, subject: str = "", want_len: Optional[int] = None) -> Optional[str]:
    """The verification code in an email, or None. Looks only near the word "code". With ``want_len`` (the page
    has that many one-character boxes) a token of exactly that length wins over an earlier one."""
    found = list(_code_tokens(f"{subject}\n{text}"))
    if want_len:
        exact = [t for t in found if len(t) == want_len]
        if exact:
            return exact[0]
    return found[0] if found else None


def _code_tokens(blob: str):
    for m in CODE_WORDS.finditer(blob):
        window = blob[m.end(): m.end() + 260]
        # a code on its own, after "code", "code:", "code is", "into the ... field on your application:"
        for tok in re.findall(r"(?<![\w@./-])([A-Za-z0-9]{4,10})(?![\w@/-]|\.\w)", window):
            low = tok.lower()
            if low in NOT_CODES or (tok.isalpha() and tok.lower() == tok) or (tok.isalpha() and tok.istitle()):
                continue
            if tok.isdigit() and len(tok) == 4 and 1900 <= int(tok) <= 2100:
                continue  # a year
            if any(c.isdigit() for c in tok) or (any(c.isupper() for c in tok[1:]) and any(c.islower() for c in tok)) \
                    or (tok.isupper() and len(tok) >= 6):
                yield tok


def extract_link(links: Iterable[str], domains: list[str]) -> Optional[str]:
    for u in links:
        host = (urlparse(u).hostname or "").lower()
        if not any(host == d or host.endswith("." + d) for d in domains):
            continue
        if LINK_WORDS.search(u):
            return u
    return None


_ACTIVE: dict[int, str] = {}  # thread id -> company being applied to (parallel workers)
_WAITING: dict[int, tuple[str, tuple[str, ...]]] = {}  # thread id -> (company, sender domains) awaiting mail
_ACTIVE_LOCK = threading.Lock()


def set_active(company: Optional[str]) -> None:
    with _ACTIVE_LOCK:
        if company:
            _ACTIVE[threading.get_ident()] = company.strip().lower()
        else:
            _ACTIVE.pop(threading.get_ident(), None)


def _waiting(company: Optional[str], domains: tuple[str, ...] = ()) -> None:
    with _ACTIVE_LOCK:
        if company is None:
            _WAITING.pop(threading.get_ident(), None)
        else:
            _WAITING[threading.get_ident()] = (company.strip().lower(), tuple(domains))


def _others_waiting_on(company: str, domains: list[str]) -> bool:
    """Another worker is waiting for mail from the same portal right now, so portal mail is ambiguous."""
    me = threading.get_ident()
    with _ACTIVE_LOCK:
        return any(t != me and c != company and set(d) & set(domains) for t, (c, d) in _WAITING.items())


def relevant(sender: str, subject: str, text: str, site_domains: list[str], company: str) -> bool:
    """Only mail from the portal being applied to, or naming the employer, counts. While other workers
    are applying elsewhere at the same time, portal mail must also name this employer."""
    m = re.search(r"@([\w.-]+)", sender or "")
    sdom = (m.group(1) if m else "").lower()
    comp = (company or "").strip().lower()
    if any(sdom == d or sdom.endswith("." + d) for d in site_domains):
        if not _others_waiting_on(comp, site_domains):
            return True
        return bool(comp) and (comp in (subject or "").lower() or comp in (text or "")[:3000].lower())
    return bool(comp) and len(comp) >= 3 and (comp in (subject or "").lower() or comp in (sender or "").lower())


# ---------------------------------------------------------------- Gmail API
class Mailbox:
    def __init__(self, creds=None):
        self.creds = creds or credentials()
        self._s = None

    @property
    def ok(self) -> bool:
        return self.creds is not None

    def _session(self):
        if self._s is None:
            from google.auth.transport.requests import AuthorizedSession
            self._s = AuthorizedSession(self.creds)
        return self._s

    def search_ids(self, query: str, limit: int = 10) -> list[str]:
        r = self._session().get(f"{API}/messages", params={"q": query, "maxResults": limit}, timeout=30)
        r.raise_for_status()
        return [m["id"] for m in r.json().get("messages", [])]

    def get(self, mid: str) -> tuple[email.message.Message, datetime]:
        r = self._session().get(f"{API}/messages/{mid}", params={"format": "raw"}, timeout=30)
        r.raise_for_status()
        j = r.json()
        received = datetime.fromtimestamp(int(j.get("internalDate", "0")) / 1000, tz=timezone.utc)
        return email.message_from_bytes(_b64(j["raw"])), received

    def find_verification(self, *, site: str, company: str, since: datetime, want: str = "code",
                          want_len: Optional[int] = None) -> Optional[dict]:
        """Newest code (or link) for this site sent after `since`."""
        domains = sender_domains(site)
        terms = [f"from:{d}" for d in domains]
        if company and len(company) >= 3:
            terms.append(f'subject:"{company}"')
        q = f"newer_than:1d ({' OR '.join(terms)})"
        for mid in self.search_ids(q, 10):
            msg, received = self.get(mid)
            if received < since.astimezone(timezone.utc).replace(microsecond=0) - _skew():
                continue
            sender, subject = msg.get("From", ""), _subject(msg)
            text, links = message_text(msg)
            if not relevant(sender, subject, text, domains, company):
                continue
            if want == "receipt":
                value = subject if RECEIPT.search(f"{subject}\n{text[:3000]}") else None
            else:
                value = extract_code(text, subject, want_len) if want == "code" else extract_link(links, domains)
            if value:
                m = re.search(r"@([\w.-]+)", sender)
                return {want: value, "from": m.group(1) if m else "", "received": received.isoformat()}
        return None

    def wait_for_verification(self, *, site: str, company: str, since: datetime, want: str = "code",
                              timeout: float = 150, poll: float = 8, want_len: Optional[int] = None) -> Optional[dict]:
        deadline = time.time() + timeout
        _waiting(company, tuple(sender_domains(site)))
        try:
            while True:
                try:
                    hit = self.find_verification(site=site, company=company, since=since, want=want,
                                                 **({"want_len": want_len} if want_len else {}))
                except Exception as e:
                    log.warning("gmail lookup failed: %s", type(e).__name__)
                    hit = None
                if hit or time.time() >= deadline:
                    if hit:
                        log.info("found a %s from %s", want, hit["from"])
                    return hit
                time.sleep(poll)
        finally:
            _waiting(None)

    def raw_messages(self, query: str, limit: int = 50) -> Iterable[email.message.Message]:
        for mid in self.search_ids(query, limit):
            yield self.get(mid)[0]


def _skew():
    from datetime import timedelta
    return timedelta(seconds=90)


def _subject(msg) -> str:
    from email.header import decode_header
    out = []
    for part, enc in decode_header(msg.get("Subject", "") or ""):
        out.append(part.decode(enc or "utf-8", "replace") if isinstance(part, bytes) else part)
    return "".join(out)
