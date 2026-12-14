"""Every typed answer is checked before it is sent: right kind of answer, every part of an open question."""
from job_agent.config import LlmSettings, LocalLlmSettings
from job_agent.profile.llm import LLM
from job_agent.profile.answers import JobContext
from job_agent.profile.vet import problem

LLMQ = ("Which LLM platforms have you built production or near-production solutions with? (Claude / Gemini / OpenAI "
        "/ open-source-self-hosted) → then briefly describe the most substantial thing you built and which model(s) "
        "powered it.")
REUSE = ("Describe something reusable you built - a component library, template, framework, or internal tool - that "
         "let non-engineers accomplish work on their own. Include how you made it self-serve and how you tracked or "
         "maintained it as adoption grew.")


def test_weak_answers_are_caught():
    assert "links" in problem(LLMQ, "textarea", "https://github.com/example/a, https://github.com/example/b", source="profile:projects")
    assert "None" in problem(REUSE, "textarea", "None", source="generated")
    assert "short" in problem("What customer-facing experience do you have? Describe it.", "textarea",
                              "Exchange: 8+ client sessions.", source="generated")
    assert "place" in problem("Can you work 5 days in our NYC office?", "text", "Springfield, NJ",
                              source="ai_mapped:profile:city")
    partial = ("I built a templating script that generated many websites for a client from one template, which "
               "replaced manual builds.")
    assert "every part" in problem(REUSE, "textarea", partial, source="generated")


def test_good_answers_pass():
    assert problem(LLMQ, "textarea", "I've built with Claude and OpenAI. The most substantial was a job-application "
                   "agent powered by Claude, with a local open-source model for short answers.", source="generated") is None
    assert problem("Can you work 5 days in our NYC office?", "text", "Yes", source="rule:onsite") is None
    assert problem("Do you speak any languages other than English?", "text", "Spanish", source="profile:languages") is None
    assert problem("Which university did you last attend?", "text", "Example University", source="profile") is None
    assert problem("Please share links to open source projects you own", "text", "https://github.com/example/a") is None


def _llm(gen, verdicts):
    llm = LLM(LlmSettings(backend="none"), 20)
    vs = iter(verdicts)
    llm.judge = lambda q, a: next(vs)
    llm.call = lambda prompt, **kw: gen
    return llm


def test_off_topic_answer_rewritten_once_then_held_back():
    from job_agent.config import Profile
    ctx, p = JobContext(company="DemoCorp", title="Engineer", location="New York, NY"), Profile()
    assert _llm("Fixed answer", [{"ok": False, "missing": "how it was tracked"}, {"ok": True, "missing": ""}]
                )._on_topic("draft", REUSE, ctx, p) == "Fixed answer"
    assert _llm("still off", [{"ok": False, "missing": "x"}, {"ok": False, "missing": "x"}]
                )._on_topic("draft", REUSE, ctx, p) is None
    assert _llm("unused", [{"ok": True, "missing": ""}])._on_topic("draft", REUSE, ctx, p) == "draft"


def test_written_answers_default_to_claude():
    lc = LocalLlmSettings()
    assert "generate" not in lc.tasks and "cover_letter" not in lc.tasks and "generate" in lc.when_cloud_limited


def test_where_question_answered_yes_is_caught_short_fields_pass():
    assert "where" in problem("From where do you intend to work?", "text", "Yes", source="profile:country")
    assert problem("How did you hear about this job?", "text", "Company website", source="default:how_heard") is None
    assert problem("What year did you graduate high school?", "text", "2022") is None


def test_rule_fixes_from_audit():
    from job_agent.profile.answers import RULES
    rx = dict((r[0], r[1]) for r in RULES)
    assert not rx["duolingo"].search("why are you interested in duolingo?")
    assert rx["duolingo"].search("do you have a duolingo english test score?")
    assert rx["full_name"].search("please indicate your acceptance to the above described recording policy by typing your name.")
    assert problem("What is the name of your current or most recent employer?", "text", "Example Corp") is None
    assert problem("How did you learn about this position", "text", "Company website") is None
    assert "None" in problem("Have you ever worked for Example Corp?", "text", "N/A", source="profile:previous_employers")
