"""The local model learning from Claude: answer memory, shadow comparisons, routing by agreement."""
import json

import pytest

from job_agent.profile.answers import Field
from test_local_llm import CTX, FakeCloud, FakeOllama, make_llm


@pytest.fixture(autouse=True)
def sync(monkeypatch):
    import job_agent.inference.learning as L
    monkeypatch.setattr(L, "SYNC", True)


def test_answer_memory_matches_similar_questions_with_same_options():
    from job_agent.inference.learning import remember, similar
    remember("choose", "Are you willing to work onsite 3 days a week?", ["Yes", "No"], {"choice": "Yes"})
    remember("choose", "Are you willing to relocate?", ["Yes", "No"], {"choice": "Yes"})
    hits = similar("choose", "Willing to work onsite three days per week?", ["No", "Yes"])
    assert hits and hits[0]["question"].startswith("Are you willing to work onsite")
    assert similar("choose", "Willing to work onsite three days per week?", ["Yes", "No", "Maybe"]) == []
    assert similar("choose", "What is your favorite color?", ["Yes", "No"]) == []


def test_cloud_answer_is_remembered_shadowed_and_shown_to_local(profile):
    from job_agent.inference.learning import agreement
    fake = FakeOllama(reply='{"choice": "Yes"}')
    cloud = FakeCloud(reply='{"choice": "Yes"}')
    llm = make_llm(fake, cloud, learn=True, tasks=["classify"])  # choose runs on Claude
    q = Field("q", "Are you willing to work onsite 3 days a week?", "radio", options=["Yes", "No"])
    assert llm.choose(q, CTX, profile) == "Yes" and llm.last_used == "claude"
    assert agreement("choose") == (1, 1.0)  # the GPU made the same call in the background and agreed
    assert len(fake.chats) == 1
    # now on the GPU: a similar question gets Claude's earlier answer as an example
    llm2 = make_llm(fake, FakeCloud(), learn=True, tasks=["choose"])
    q2 = Field("q", "Willing to work onsite three days per week?", "radio", options=["Yes", "No"])
    assert llm2.choose(q2, CTX, profile) == "Yes" and llm2.last_used == "local"
    prompt = fake.chats[-1]["messages"][1]["content"]
    assert "<earlier_answers>" in prompt and "Are you willing to work onsite 3 days a week?" in prompt


def test_local_answers_never_become_examples(profile):
    from job_agent.inference.learning import similar
    fake = FakeOllama(reply='{"choice": "No"}')
    llm = make_llm(fake, FakeCloud(), learn=True, tasks=["choose"])
    llm.choose(Field("q", "Do you have a car?", "radio", options=["Yes", "No"]), CTX, profile)
    assert similar("choose", "Do you have a car available?", ["Yes", "No"]) == []


def test_disagreement_and_failures_are_counted(profile):
    from job_agent.inference.learning import agreement
    fake = FakeOllama(reply='{"choice": "No"}')
    llm = make_llm(fake, FakeCloud(reply='{"choice": "Yes"}'), learn=True, tasks=[])
    llm.choose(Field("q", "Q one?", "radio", options=["Yes", "No"]), CTX, profile)
    assert agreement("choose") == (1, 0.0)
    bad = make_llm(FakeOllama(reply="not json"), FakeCloud(reply='{"choice": "Yes"}'), learn=True, tasks=["choose"])
    assert bad.choose(Field("q", "Q two?", "radio", options=["Yes", "No"]), CTX, profile) == "Yes"
    assert agreement("choose") == (2, 0.0)


def test_spot_check_of_local_answers(profile):
    from job_agent.inference.learning import agreement
    fake = FakeOllama(reply='{"choice": "Yes"}')
    cloud = FakeCloud(reply='{"choice": "Yes"}')
    llm = make_llm(fake, cloud, learn=True, tasks=["choose"])
    llm.learn.shadow_cloud_rate = 1.0
    assert llm.choose(Field("q", "Q?", "radio", options=["Yes", "No"]), CTX, profile) == "Yes"
    assert llm.last_used == "local" and len(cloud.calls) == 1 and agreement("choose") == (1, 1.0)


def test_tasks_move_by_agreement():
    from job_agent.config import LocalLlmSettings
    from job_agent.inference.learning import record, routed_tasks
    lc = LocalLlmSettings(tasks=["choose"], allow_submitted_tasks=True)
    assert routed_tasks(lc) == {"choose"}
    for _ in range(49):
        record("fit_check", True, "local_vs_cloud")
    assert "fit_check" not in routed_tasks(lc)  # 49 checks: not enough yet
    record("fit_check", True, "local_vs_cloud")
    assert "fit_check" in routed_tasks(lc)
    for i in range(50):
        record("choose", i % 3 == 0, "spot_check")  # 34% agreement
    assert "choose" not in routed_tasks(lc)
    lc.learning.auto_route = False
    assert routed_tasks(lc) == {"choose"}
