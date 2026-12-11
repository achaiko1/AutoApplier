"""One-time Gmail tidy-up: two labels and two filters, applied to existing mail too.

* "Job codes"         - verification / security code emails, out of the inbox
* "Applications sent" - automatic "thanks for applying" receipts, out of the inbox

Mail that mentions an interview, scheduling, availability or next steps is never matched, so replies
from people stay in the inbox. This uses a separate sign-in with wider Gmail access that is used once
and never saved; the agent's own access stays read-only.
"""
from __future__ import annotations

import json
from typing import Optional

from .google_setup import CLIENT_FILE

SCOPES = ["https://www.googleapis.com/auth/gmail.settings.basic", "https://www.googleapis.com/auth/gmail.modify"]
API = "https://gmail.googleapis.com/gmail/v1/users/me"

KEEP_HUMAN = '-interview -schedule -scheduling -availability -"next steps" -"phone screen"'
RULES = [
    ("Job codes",
     'subject:("security code" OR "verification code" OR "verify your email" OR "confirm your email" OR passcode '
     'OR "one-time code" OR "one time code") ' + KEEP_HUMAN),
    ("Applications sent",
     # automatic receipts: from a no-reply address with an application subject. Judged on the subject, so
     # "we'll reach out about next steps" in the body doesn't keep a receipt in the inbox, while an interview
     # invite ("Interview availability ...") stays.
     'from:(no-reply OR noreply OR "do-not-reply" OR donotreply OR "no_reply") '
     'subject:("thank you for applying" OR "thanks for applying" OR "application received" OR "your application" '
     'OR "application for" OR "application to" OR "we\'ve got it" OR "thank you for your application" '
     'OR "thanks for your application" OR "application submitted") '
     '-subject:(interview OR schedule OR scheduling OR availability OR "next steps" OR invitation OR assessment)'),
]


def _session():
    if not CLIENT_FILE.exists():
        raise SystemExit(f"Google sign-in isn't set up (missing {CLIENT_FILE}); run google-login first.")
    from google.auth.transport.requests import AuthorizedSession
    from google_auth_oauthlib.flow import InstalledAppFlow
    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_FILE), SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent")  # not saved anywhere: used once
    return AuthorizedSession(creds)


def _json(r) -> dict:
    """Gmail answers some calls with an empty body (e.g. listing filters when there are none)."""
    r.raise_for_status()
    if not (r.content or b"").strip():
        return {}
    try:
        return r.json()
    except ValueError:
        return {}


def _label_id(s, name: str) -> str:
    for lab in _json(s.get(f"{API}/labels", timeout=30)).get("labels", []):
        if lab["name"].lower() == name.lower():
            return lab["id"]
    r = s.post(f"{API}/labels", json={"name": name, "labelListVisibility": "labelShow",
                                       "messageListVisibility": "show"}, timeout=30)
    return _json(r)["id"]


def _ensure_filter(s, query: str, label_id: str) -> str:
    found = False
    for f in _json(s.get(f"{API}/settings/filters", timeout=30)).get("filter", []):
        q = (f.get("criteria") or {}).get("query")
        if q == query:
            found = True
        elif label_id in ((f.get("action") or {}).get("addLabelIds") or []):
            _json(s.delete(f"{API}/settings/filters/{f['id']}", timeout=30))  # an older version of this filter
    if found:
        return "already there"
    body = {"criteria": {"query": query}, "action": {"addLabelIds": [label_id], "removeLabelIds": ["INBOX"]}}
    r = s.post(f"{API}/settings/filters", json=body, timeout=30)
    r.raise_for_status()
    return "created"


def _apply_existing(s, query: str, label_id: str, limit: int = 5000) -> int:
    ids: list[str] = []
    token: Optional[str] = None
    while len(ids) < limit:
        params = {"q": f"in:inbox {query}", "maxResults": 500}
        if token:
            params["pageToken"] = token
        data = _json(s.get(f"{API}/messages", params=params, timeout=30))
        ids += [m["id"] for m in data.get("messages", [])]
        token = data.get("nextPageToken")
        if not token:
            break
    for i in range(0, len(ids), 1000):
        r = s.post(f"{API}/messages/batchModify", json={"ids": ids[i:i + 1000], "addLabelIds": [label_id],
                                                       "removeLabelIds": ["INBOX"]}, timeout=60)
        r.raise_for_status()
    return len(ids)


def setup() -> list[dict]:
    s = _session()
    out = []
    for name, query in RULES:
        lid = _label_id(s, name)
        state = _ensure_filter(s, query, lid)
        moved = _apply_existing(s, query, lid)
        out.append({"label": name, "filter": state, "moved_from_inbox": moved})
    return out


if __name__ == "__main__":
    print(json.dumps(setup(), indent=1))
