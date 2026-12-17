import json
import os
import stat
from datetime import datetime, timedelta, timezone

import pytest

from job_agent.profile.answers import Answer, AnswerEngine, Field, JobContext, Unresolved

CTX = JobContext(company="ExampleCo", title="Software Engineer", location="New York, NY", geo_priority=1)


def ans(profile, label, type="select", options=("Yes", "No"), ctx=CTX):
    r = AnswerEngine(profile).resolve(Field(key="q", label=label, type=type, required=True, options=list(options)), ctx)
    return r


# ---------------------------------------------------------------- answer rules
@pytest.mark.parametrize("label,expected", [
    ("Are you legally authorized to work in the United States?", "Yes"),
    ("Will you now or in the future require sponsorship for employment visa status?", "No"),
    ("Are you at least 18 years of age?", "Yes"),
    ("Have you ever been convicted of a felony?", "No"),
    ("Are you willing to undergo a background check?", "Yes"),
])
def test_basic_answers(profile, label, expected):
    r = ans(profile, label)
    assert isinstance(r, Answer) and r.value == expected, (label, r)


def test_sponsorship_never_inherits_authorization_yes(profile):
    r = ans(profile, "Do you require visa sponsorship to work in the US?")
    assert isinstance(r, Answer) and r.value == "No"


def test_double_negative_not_guessed(profile):
    # "not authorized" phrasing must not reuse the plain authorization answer blindly
    r = ans(profile, "Are you NOT legally authorized to work in the United States?")
    assert isinstance(r, Unresolved) or r.value == "No"


def test_clearance_not_inherited(profile):
    r = ans(profile, "Do you currently hold an active security clearance?")
    assert isinstance(r, Unresolved) or r.value == "No"


def test_unconfirmed_disclosure_goes_to_review(profile):
    profile.disclosures.pop("non_compete")
    r = ans(profile, "Are you bound by a non-compete agreement?")
    assert isinstance(r, Unresolved)


def test_unknown_question_goes_to_review(profile):
    r = ans(profile, "Describe your favourite distributed systems paper.", type="textarea", options=())
    assert isinstance(r, Unresolved)


def test_non_us_job_authorization_not_assumed(profile):
    ctx = JobContext(company="X", title="SWE", location="London, United Kingdom")
    r = ans(profile, "Are you legally authorized to work in the country where this job is located?", ctx=ctx)
    assert isinstance(r, Unresolved) or r.value != "Yes"


# ---------------------------------------------------------------- tailoring validator
def test_tailor_validator_rejects_changed_metrics():
    from job_agent.profile.tailor import validate_bullet
    o = "Built a C++ market data handler processing 2M messages per second with <1ms latency."
    assert validate_bullet(o, "Built a C++ market data handler processing 3M messages per second with <1ms latency.", o)
    assert validate_bullet(o, "Built a Rust and C++ market data handler processing 2M messages per second with <1ms latency.", o)
    assert validate_bullet(o, "Engineered a low-latency C++ market data handler processing 2M messages per second with <1ms latency.", o) is None


def test_reorder_only_keeps_all_bullets(profile):
    from job_agent.profile.tailor import reorder_only
    t = reorder_only(profile, "We need Python tooling experts")
    assert sorted(t.experience[0]["bullets"]) == sorted(profile.experience[0].bullets)
    assert sorted(t.skills) == sorted(profile.skills)


# ---------------------------------------------------------------- grounded template cover letter
def test_template_cover_letter_is_grounded(profile):
    from job_agent.profile.coverletter import template_cover_letter
    ctx = JobContext(company="ExampleCo", title="C++ Engineer", location="New York, NY",
                     description="We want C++ and Linux experience for low-latency systems.", geo_priority=1)
    text = template_cover_letter(ctx, profile)
    assert "ExampleCo" in text and "Acme Trading" in text and "2M messages per second" in text
    assert "C++ and Linux" in text
    assert "Rust" not in text and "passion" not in text.lower()


# ---------------------------------------------------------------- DB: dedupe, promotion, crash recovery
def _raw(**kw):
    from job_agent.models import RawJob
    base = dict(source="remoteok", source_job_id="1", company="ExampleCo", title="Software Engineer",
                location="New York, NY", url="https://remoteok.com/1")
    base.update(kw)
    return RawJob(**base)


def test_cross_source_dedupe_promotes_ats(data_dir):
    from job_agent.db import DB
    db = DB()
    a, new_a = db.upsert_job(_raw())
    b, new_b = db.upsert_job(_raw(source="greenhouse", source_job_id="99", url="https://boards.greenhouse.io/x/jobs/99",
                                  ats="greenhouse", ats_company="exampleco", ats_job_id="99"))
    assert new_a
    rows = {r["id"]: r for r in db.q("SELECT id, status, duplicate_of FROM jobs")}
    assert rows[b]["duplicate_of"] is None and rows[b]["status"] == "DISCOVERED"
    assert rows[a]["duplicate_of"] == b and rows[a]["status"] == "DUPLICATE"
    # re-seeing the same posting does not create a new row
    assert db.upsert_job(_raw())[1] is False


def test_crash_after_submit_click_is_uncertain(data_dir):
    from job_agent.db import DB
    db = DB()
    j1, _ = db.upsert_job(_raw(source_job_id="1"))
    j2, _ = db.upsert_job(_raw(source_job_id="2", title="Backend Engineer", url="https://remoteok.com/2"))
    a1 = db.start_attempt(j1, "live")
    db.mark_submit_clicked(a1)
    db.start_attempt(j2, "live")
    assert db.recover_interrupted() == 2
    assert db.job(j1)["status"] == "SUBMISSION_UNCERTAIN"
    assert db.job(j2)["status"] == "QUALIFIED"
    assert db.already_applied("ExampleCo", "Software Engineer", None)


# ---------------------------------------------------------------- AI backends
FAKE = """#!/bin/sh
cat > /dev/null
case "$FAKE_MODE" in
  ok) echo '{"type":"result","is_error":false,"result":"OK"}';;
  schema) echo '{"type":"result","is_error":false,"result":"","structured_output":{"rule":"email"}}';;
  answer) echo '{"type":"result","is_error":false,"result":"I built an API layer where rate limiting and latency mattered."}';;
  limit) echo '{"type":"result","is_error":true,"result":"Claude usage limit reached. Your limit resets 3pm (America/New_York)"}'; exit 1;;
esac
"""


@pytest.fixture
def fake_claude(tmp_path):
    import sys
    if sys.platform == "win32":
        pytest.skip("uses a shell-script stand-in for the claude CLI")
    p = tmp_path / "claude"
    p.write_text(FAKE)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


def test_no_backend_is_free_and_silent():
    from job_agent.config import LlmSettings
    from job_agent.profile.llm import LLM
    llm = LLM(LlmSettings(backend="none"), 6)
    assert not llm.configured and llm.call("x") is None and llm.waiting() is None


def test_cli_backend_ok_and_schema(fake_claude, monkeypatch):
    from job_agent.config import LlmSettings
    from job_agent.profile.llm import LLM
    llm = LLM(LlmSettings(backend="claude_code", cli_path=fake_claude), 6)
    monkeypatch.setenv("FAKE_MODE", "ok")
    assert llm.call("hi") == "OK"
    monkeypatch.setenv("FAKE_MODE", "schema")
    assert llm.classify(Field(key="e", label="E-mail", type="text"), CTX, None) == "email"


def test_cli_limit_makes_agent_wait(fake_claude, monkeypatch):
    from job_agent.config import LlmSettings
    from job_agent.profile.llm import LLM, clear_limit
    monkeypatch.setenv("FAKE_MODE", "limit")
    llm = LLM(LlmSettings(backend="claude_code", cli_path=fake_claude, on_limit="wait"), 6)
    assert llm.call("hi") is None
    w = llm.waiting()
    assert w and datetime.fromisoformat(w["until"]) > datetime.now(timezone.utc)
    assert LLM(LlmSettings(backend="claude_code", cli_path=fake_claude, on_limit="fallback"), 6).waiting() is None
    clear_limit()
    assert llm.waiting() is None


def test_answer_that_mentions_rate_limiting_is_not_a_limit(fake_claude, monkeypatch):
    from job_agent.config import LlmSettings
    from job_agent.profile.llm import LLM, clear_limit
    clear_limit()
    monkeypatch.setenv("FAKE_MODE", "answer")
    llm = LLM(LlmSettings(backend="claude_code", cli_path=fake_claude, on_limit="wait"), 6)
    assert "rate limiting" in llm.call("hi")
    assert llm.waiting() is None


def test_per_application_call_cap(fake_claude, monkeypatch):
    from job_agent.config import LlmSettings
    from job_agent.profile.llm import LLM
    monkeypatch.setenv("FAKE_MODE", "ok")
    llm = LLM(LlmSettings(backend="claude_code", cli_path=fake_claude), 2)
    assert [llm.call("a"), llm.call("b"), llm.call("c")] == ["OK", "OK", None]
    llm.begin_application()
    assert llm.call("d") == "OK"


def test_parse_reset_formats():
    from job_agent.profile.llm import parse_reset
    now = datetime(2026, 12, 10, 17, 0, tzinfo=timezone.utc)  # noon New York
    t = parse_reset("limit reached · resets 3pm (America/New_York)", 60, now=now)
    assert t == datetime(2026, 12, 10, 20, 1, tzinfo=timezone.utc)
    t = parse_reset("resets 9am", 60, now=now)  # already past today -> tomorrow
    assert t.date().isoformat() == "2026-12-11"
    assert parse_reset("something odd", 45, now=now) == now + timedelta(minutes=45)


def test_api_budget_cap(monkeypatch):
    from job_agent.config import ApiBudget
    from job_agent.usage import llm_allowed, record_llm
    b = ApiBudget(anthropic_daily_usd=0.01, anthropic_monthly_usd=1)
    assert llm_allowed(b)
    record_llm("claude-haiku-5-5", 100_000, 10_000)  # $0.015
    assert not llm_allowed(b)



# ---------------------------------------------------------------- autonomy fallbacks
def test_history_fields_use_resume_entries(profile):
    eng = AnswerEngine(profile)
    f = Field(key="m", label="Start date month", type="select", required=True, options=["January", "June", "July"], section="employment")
    assert eng.resolve(f, CTX).value == "June"
    f = Field(key="y", label="End date year", type="text", required=True, section="education")
    assert eng.resolve(f, CTX).value == "2026"
    f = Field(key="c", label="Company name", type="text", required=True, section="employment")
    assert eng.resolve(f, CTX).value == "Acme Trading"


def test_ai_fallbacks_for_non_legal_questions(profile):
    eng = AnswerEngine(profile, generator=lambda f, c, p: "Linux Mint", chooser=lambda f, c, p: "Junior-friendly")
    r = eng.resolve(Field(key="a", label="What is your go-to Linux distribution?", type="text", required=True), CTX)
    assert r.value == "Linux Mint" and r.source == "generated"
    r = eng.resolve(Field(key="b", label="Which of the following best describes you?", type="select", required=True,
                          options=["Junior-friendly", "Other"]), CTX)
    assert r.value == "Junior-friendly" and r.source == "ai_choice"


def test_legal_questions_never_go_to_ai(profile):
    eng = AnswerEngine(profile, generator=lambda f, c, p: "x", chooser=lambda f, c, p: "Yes")
    r = eng.resolve(Field(key="a", label="Have you ever been the subject of litigation with a former employer?",
                          type="select", required=True, options=["Yes", "No"]), CTX)
    assert isinstance(r, Unresolved)


def test_experience_not_on_resume_answers_no(profile):
    r = AnswerEngine(profile).resolve(Field(key="a", label="Do you have production experience with GenAI?", type="select",
                                            required=True, options=["Select...", "Yes", "No"]), CTX)
    assert isinstance(r, Answer) and r.value == "No"


def test_saved_answers_match_similar_wording(profile):
    from job_agent.profile.answers import norm_q
    profile.saved_answers[norm_q("Why are you interested in working at ExampleCo?")] = "Because of the trading systems work."
    r = AnswerEngine(profile).resolve(Field(key="a", label="Why are you interested in working at ExampleCo ?",
                                            type="textarea", required=True), CTX)
    assert r.source == "saved"


def test_open_source_links_question_uses_github(profile):
    p = profile.model_copy(update={"github": "https://github.com/example/demo"})
    r = AnswerEngine(p).resolve(Field(key="q", label="Please share links of any open source projects you own or have "
                                      "made contributions to", type="text", required=True), CTX)
    assert isinstance(r, Answer) and r.value == "https://github.com/example/demo"


FAKE_CODEX = """#!/bin/sh
# stand-in for `codex exec ... --output-last-message FILE -`
out=""
while [ $# -gt 0 ]; do
  if [ "$1" = "--output-last-message" ]; then out="$2"; shift; fi
  shift
done
cat > /dev/null
if [ "$FAKE_CODEX" = "limit" ]; then echo "You've hit your usage limit. Try again in 2 hours." >&2; exit 1; fi
printf 'From Codex' > "$out"
"""


def test_codex_takes_over_when_claude_hits_its_limit(fake_claude, tmp_path, monkeypatch):
    from job_agent.config import LlmSettings
    from job_agent.profile.llm import LLM, clear_limit
    codex = tmp_path / "codex"
    codex.write_text(FAKE_CODEX)
    codex.chmod(codex.stat().st_mode | stat.S_IEXEC)
    cfg = LlmSettings(backend="claude_code", cli_path=fake_claude, on_limit="wait", fallback="codex", codex_path=str(codex))
    monkeypatch.setenv("FAKE_MODE", "limit")
    llm = LLM(cfg, 6)
    assert llm.call("hi") == "From Codex" and llm.last_used == "codex"
    assert llm.waiting() is None  # still working through ChatGPT
    monkeypatch.setenv("FAKE_CODEX", "limit")
    assert llm.call("hi") is None
    w = llm.waiting()
    assert w and datetime.fromisoformat(w["until"]) > datetime.now(timezone.utc)  # both out: wait for the first reset
    clear_limit()


def test_tailor_targets_screener_keywords_truthfully(profile):
    import json
    from job_agent.profile.tailor import keyword_coverage, posting_keywords, tailor
    jd = "We want C++ and Linux experience for low-latency trading systems. C++ daily. Rust a plus."
    kws = posting_keywords(jd)
    assert kws[0] == "C++" and "Linux" in kws and "low-latency" in kws
    seen = {}

    class FakeLLM:
        available = True

        def call(self, prompt, **k):
            seen["prompt"] = prompt
            e = profile.experience[0]
            return json.dumps({"summary": profile.summary, "skills_order": list(profile.skills), "projects_order": [],
                               "experience": [{"index": 0, "bullets": [{"source": j, "text": b} for j, b in enumerate(e.bullets)]}]})

    t = tailor(profile, "X", "C++ Engineer", jd, FakeLLM())
    assert "<screener_keywords>" in seen["prompt"]
    owned = json.loads(seen["prompt"].split("already backs, most important first: ")[1].split("]")[0] + "]")
    assert "C++" in owned and "Rust" not in owned  # only terms the resume backs are offered
    assert "before" in t.coverage and any("keyword match" in c for c in t.changes)
    assert keyword_coverage(jd, "C++ on Linux")[0] > keyword_coverage(jd, "Java")[0]


def test_polish_removes_generated_phrasing():
    from job_agent.profile.llm import polish
    out = polish("Certainly! I am excited to join ExampleCo — I leverage Python. I'm thrilled about the team. "
                 "In today's fast-paced world, speed matters.")
    assert out == "I want to join ExampleCo, I use Python. I'm interested in the team. Speed matters."
    assert polish(None) is None and polish("Built a 3x faster parser.") == "Built a 3x faster parser."


def test_all_workday_hosts_share_one_slow_lane():
    from job_agent.http import Http
    h = Http(rps_per_host=50)
    assert h._lane("acme.wd5.myworkdayjobs.com") == h._lane("other.wd1.myworkdayjobs.com")
    assert h._lane("acme.wd5.myworkdayjobs.com")[1] >= 2
    assert h._lane("boards-api.greenhouse.io") == ("boards-api.greenhouse.io", 0.0)
