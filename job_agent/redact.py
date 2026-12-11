"""Keep API keys and tokens out of logs and stored error text."""
from __future__ import annotations

import logging
import re
from pathlib import Path

_SECRET = re.compile(r"(?i)((?:api_?key|access_token|token|key|secret|password)=)[^&\s\"']+")
_PATH_KEY = re.compile(r"(jooble\.org/api/)[^\s'\"/?]+")
_BEARER = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{12,}")


def redact(text: str) -> str:
    return _PATH_KEY.sub(r"\1[redacted]", _BEARER.sub(r"\1[redacted]", _SECRET.sub(r"\1[redacted]", text or "")))


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        clean = redact(msg)
        if clean != msg:
            record.msg, record.args = clean, ()
        return True


def scrub_logs(folder: Path) -> int:
    """Remove keys that older versions wrote to the log files. Returns the number of files changed."""
    n = 0
    for f in Path(folder).glob("*.log*"):
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
            clean = redact(text)
            if clean != text:
                f.write_text(clean, encoding="utf-8")
                n += 1
        except OSError:
            pass
    return n
