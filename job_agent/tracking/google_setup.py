"""One-time Google sign-in for the tracker (`python -m job_agent google-login`).

Uses your own Google account (OAuth, desktop app flow), so the spreadsheet and the resume
PDFs are owned by you and live in your Drive. Scopes are limited to files this app creates
(drive.file) plus Sheets, and read-only Gmail (verification codes that application portals
email you, and job-alert emails; the app can never send, delete or change mail). Then it creates the spreadsheet with all tabs and a Drive folder
for submitted resume versions, and records their ids in .env.
"""
from __future__ import annotations

import re
from pathlib import Path

from ..config import REPO_ROOT
from .drive import SCOPES

CLIENT_FILE = REPO_ROOT / "secrets" / "google_oauth_client.json"
TOKEN_FILE = REPO_ROOT / "secrets" / "google_token.json"
ENV_FILE = REPO_ROOT / ".env"


def set_env(key: str, value: str) -> None:
    """Set KEY=value in .env (replacing an existing line), and in this process."""
    import os
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    out, done = [], False
    for ln in lines:
        if re.match(rf"^\s*{re.escape(key)}\s*=", ln):
            out.append(f"{key}={value}")
            done = True
        else:
            out.append(ln)
    if not done:
        out.append(f"{key}={value}")
    ENV_FILE.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.environ[key] = value


def login(spreadsheet_name: str, gmail: bool = True) -> dict:
    import os
    from ..mailbox import GMAIL_SCOPE
    scopes = SCOPES + ([GMAIL_SCOPE] if gmail else [])
    if not CLIENT_FILE.exists():
        raise SystemExit(f"Put the OAuth client file you downloaded from Google Cloud at:\n  {CLIENT_FILE}\n"
                         "(Desktop app client; see docs/OPERATIONS.md, 'Google Sheets').")
    from google_auth_oauthlib.flow import InstalledAppFlow
    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_FILE), scopes)
    creds = flow.run_local_server(port=0, prompt="consent", access_type="offline",
                                  authorization_prompt_message="Opening your browser to sign in to Google...",
                                  success_message="Signed in. You can close this tab and go back to the terminal.")
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
    set_env("GOOGLE_OAUTH_TOKEN_FILE", str(TOKEN_FILE))
    # a stale service-account path from .env.example would otherwise be tried
    if os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE") and not Path(os.environ["GOOGLE_SERVICE_ACCOUNT_FILE"]).exists():
        set_env("GOOGLE_SERVICE_ACCOUNT_FILE", "")

    import gspread
    gc = gspread.authorize(creds)
    sid = os.environ.get("GOOGLE_SHEET_ID", "")
    sh = None
    if sid:
        try:
            sh = gc.open_by_key(sid)
        except Exception:
            sh = None
    if sh is None:
        sh = gc.create(spreadsheet_name)
        set_env("GOOGLE_SHEET_ID", sh.id)

    if not os.environ.get("GOOGLE_DRIVE_FOLDER_ID"):
        from google.auth.transport.requests import AuthorizedSession
        r = AuthorizedSession(creds).post("https://www.googleapis.com/drive/v3/files?fields=id",
                                          json={"name": "Job Agent - submitted resumes",
                                                "mimeType": "application/vnd.google-apps.folder"})
        r.raise_for_status()
        set_env("GOOGLE_DRIVE_FOLDER_ID", r.json()["id"])
    out = {"sheet_url": sh.url, "sheet_id": sh.id, "folder_id": os.environ.get("GOOGLE_DRIVE_FOLDER_ID")}
    if gmail:
        out["gmail"] = check_gmail(creds)
    return out


def check_gmail(creds=None) -> str:
    """'ok', or a sentence saying what to fix."""
    from google.auth.transport.requests import AuthorizedSession
    from ..mailbox import API, credentials
    creds = creds or credentials()
    if creds is None:
        return "not signed in with Gmail access: run  python -m job_agent google-login"
    r = AuthorizedSession(creds).get(f"{API}/profile", timeout=30)
    if r.status_code == 200:
        return "ok"
    if r.status_code == 403 and ("has not been used" in r.text or "disabled" in r.text):
        m = re.search(r"https://console\.developers\.google\.com/apis/api/gmail\.googleapis\.com/overview\?project=\d+", r.text)
        return ("the Gmail API is not turned on in your Google Cloud project. Open "
                + (m.group(0) if m else "https://console.cloud.google.com/apis/library/gmail.googleapis.com")
                + " , click Enable, wait a minute, then run  python -m job_agent gmail-test")
    return f"Gmail returned HTTP {r.status_code}"
