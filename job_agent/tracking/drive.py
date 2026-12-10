"""Upload submitted (tailored) resume PDFs to Google Drive so each Sheet row can link
the exact version that was sent. Uses the same Google credentials as Sheets.

Set GOOGLE_DRIVE_FOLDER_ID to a folder shared with the service account (a Shared
Drive folder is best: service accounts have no storage of their own), or use
GOOGLE_OAUTH_TOKEN_FILE (authorized-user JSON) so files are owned by you.
Without Drive, the Sheet shows the local file path instead.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Optional

log = logging.getLogger("job_agent.drive")
SCOPES = ["https://www.googleapis.com/auth/drive.file", "https://www.googleapis.com/auth/spreadsheets"]


def credentials():
    tok = os.environ.get("GOOGLE_OAUTH_TOKEN_FILE")
    if tok and Path(tok).exists():
        from google.oauth2.credentials import Credentials
        return Credentials.from_authorized_user_file(tok, SCOPES)
    sa = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE")
    if sa and Path(sa).exists():
        from google.oauth2.service_account import Credentials as SACreds
        return SACreds.from_service_account_file(sa, scopes=SCOPES)
    return None


def upload_pdf(path: Path) -> Optional[str]:
    folder = os.environ.get("GOOGLE_DRIVE_FOLDER_ID")
    creds = credentials()
    if not creds or not folder or not path.exists():
        return None
    from google.auth.transport.requests import AuthorizedSession
    s = AuthorizedSession(creds)
    meta = {"name": path.name, "parents": [folder], "mimeType": "application/pdf"}
    boundary = "jobagentboundary"
    body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(meta)}\r\n"
            f"--{boundary}\r\nContent-Type: application/pdf\r\n\r\n").encode() + path.read_bytes() + f"\r\n--{boundary}--".encode()
    r = s.post("https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&supportsAllDrives=true"
               "&fields=id,webViewLink", data=body, headers={"Content-Type": f"multipart/related; boundary={boundary}"})
    if r.status_code >= 300:
        log.warning("Drive upload failed: %s %s", r.status_code, r.text[:200])
        return None
    return r.json().get("webViewLink")
