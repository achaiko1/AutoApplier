import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("JOB_AGENT_DATA_DIR", str(tmp_path / "data"))
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GOOGLE_OAUTH_TOKEN_FILE", "GOOGLE_SERVICE_ACCOUNT_FILE",
              "GOOGLE_SHEET_ID", "GOOGLE_DRIVE_FOLDER_ID", "ALERTS_IMAP_PASSWORD", "SERPAPI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    # never touch the real OS credential store (Windows Credential Manager) from tests
    import job_agent.accounts as acc
    monkeypatch.setattr(acc, "_keyring", lambda: None)
    # never call the real Ollama on this computer: local-model tests pass a fake transport
    monkeypatch.setenv("JOB_AGENT_LOCAL_LLM", "off")
    # no per-browser pace in tests (the real default makes each browser take 2 minutes per application)
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    default = (ROOT / "config" / "settings.default.yaml").read_text(encoding="utf-8")
    (tmp_path / "data" / "settings.yaml").write_text(
        default.replace("min_minutes_per_application: 2 ", "min_minutes_per_application: 0 "), encoding="utf-8")
    import job_agent.inference.router as router_mod
    router_mod.reset()
    # never run the real `claude` / `codex` CLIs installed on this computer: tests pass explicit fake paths
    import os
    import job_agent.profile.llm as llm_mod
    monkeypatch.setattr(llm_mod.shutil, "which", lambda name, *a, **k: name if os.path.isabs(name) and os.path.isfile(name) else None)
    monkeypatch.setattr(llm_mod.os.path, "expandvars", lambda s: os.path.join(str(tmp_path), "no-such-file"))
    return tmp_path / "data"


def _disc(ans):
    return {"answer": ans, "confirmed": True}


@pytest.fixture
def profile():
    """A fictional candidate. Never put the real user's data in tests."""
    from job_agent.config import Education, Experience, Profile
    return Profile(
        first_name="Test", last_name="Candidate", email="test@example.com", phone="(555) 010-0000",
        city="Hoboken", state="NJ", postal_code="07030",
        us_citizen=True, authorized_us=True, sponsorship_now=False, sponsorship_future=False,
        willing_to_relocate_nyc=True, open_to_onsite=True, open_to_hybrid=True, open_to_remote=True,
        over_18=True, security_clearance=None, earliest_start_date="Immediately",
        professional_experience_years=0.0,
        disclosures={"criminal_record": _disc(False), "previously_terminated": _disc(False),
                     "non_compete": _disc(False), "related_to_employee": _disc(False),
                     "background_check_consent": _disc(True), "sms_consent": _disc(True),
                     "has_no_clearance": _disc(True)},
        education=[Education(school="Example University", degree="Bachelor of Science", field="Computer Science",
                             graduation="2026-05", gpa="3.5")],
        experience=[Experience(company="Acme Trading", title="Software Engineer Intern",
                               start="2025-06", end="2025-08",
                               bullets=["Built a C++ market data handler processing 2M messages per second with <1ms latency.",
                                        "Wrote Python tooling that cut deploy time by 40%."])],
        skills=["C++", "Python", "SQL", "Linux", "Git"],
    )
