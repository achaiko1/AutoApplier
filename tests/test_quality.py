"""Writing-quality scorer: truthful numbers, no AI phrasing, specific, on-topic. Fictional data only."""
from job_agent.config import LlmSettings, Profile
from job_agent.profile.answers import JobContext
from job_agent.profile.llm import LLM
from job_agent.profile.quality import buzzwords, score
from job_agent.profile.tailor import validate_bullet

RESUME = ("Software Engineer - ExampleCo | Springfield | Jan 2024 - Dec 2024. Built a Python ingestion service "
          "that cut report latency by 40% using PostgreSQL and Redis. Project: Widget tracker in React.")
Q = "Why are you interested in this backend engineering role?"


def test_specific_truthful_answer_scores_high():
    good = ("I want backend engineering work because my best results came from it: at ExampleCo I built a Python "
            "ingestion service on PostgreSQL and Redis that cut report latency by 40%.")
    assert score(good, Q, RESUME, max_words=150).score >= 75


def test_buzzwords_and_invented_numbers_score_low():
    fluffy = ("I am passionate about leveraging cutting-edge technology in today's fast-paced landscape "
              "to drive innovative backend engineering solutions.")
    q = score(fluffy, Q, RESUME)
    assert q.score < 60 and any("overused" in i for i in q.issues)
    invented = ("I want backend engineering work: at ExampleCo I built a Python ingestion service on PostgreSQL "
                "that cut report latency by 75%.")
    q = score(invented, Q, RESUME)
    assert q.score < 50 and any("numbers not on the resume" in i for i in q.issues)


def test_buzzwords_detects_phrases():
    assert set(buzzwords("We leverage synergy.")) == {"leverage", "synergy"}
    assert buzzwords("Built a parser in Go.") == []


def test_placeholder_text_penalized():
    q = score("I built [project name] at ExampleCo using Python.", Q, RESUME)
    assert any("placeholder" in i for i in q.issues)


def test_tailored_bullet_rejects_added_buzzwords():
    orig = "Built a Python ingestion service that cut report latency by 40%."
    assert validate_bullet(orig, "Built a Python ingestion service that cut report latency by 40%.", RESUME) is None
    bad = "Leveraged Python to build a robust ingestion service that cut report latency by 40%."
    assert validate_bullet(orig, bad, RESUME).startswith("buzzwords")


def _llm(rewrite):
    llm = LLM(LlmSettings(backend="none"), 6)
    llm.call = lambda prompt, **kw: rewrite
    return llm


def test_refine_keeps_better_rewrite_and_drops_invented_numbers():
    p = Profile(resume_text=RESUME)
    ctx = JobContext(company="DemoCorp", title="Backend Engineer", location="New York, NY")
    weak = "I am passionate about leveraging cutting-edge technology to drive innovative solutions."
    strong = ("I want backend engineering work because at ExampleCo I built a Python ingestion service on "
              "PostgreSQL and Redis that cut report latency by 40%.")
    assert _llm(strong)._refine(weak, Q, ctx, p, "answer", 150) == strong
    # a rewrite that is worse (invented number) or missing leaves the original in place
    assert _llm(strong.replace("40%", "95%"))._refine(weak, Q, ctx, p, "answer", 150) == weak
    assert _llm(None)._refine(weak, Q, ctx, p, "answer", 150) == weak
    # a draft citing a number the resume doesn't have is dropped if the rewrite can't fix it
    lie = "At ExampleCo I built a Python ingestion service that cut latency by 90% with PostgreSQL and Redis."
    assert _llm(lie)._refine(lie, Q, ctx, p, "answer", 150) is None
