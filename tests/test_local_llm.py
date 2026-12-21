"""Local GPU model (Ollama) routing, GPU queue, cache and checks. A fake Ollama server stands in: tests never
call the real one."""
import json
import threading
import time

import httpx
import pytest

from job_agent.config import LlmSettings, LocalLlmSettings
from job_agent.profile.answers import Field, JobContext

CTX = JobContext("Example Co", "Software Engineer", "New York, NY", "We build trading systems in C++ and Python.")


class FakeOllama:
    """Answers /api/tags, /api/ps and /api/chat. ``reply`` is the chat content (str or callable(body))."""

    def __init__(self, reply="OK", up=True, done_reason="stop"):
        self.reply, self.up, self.done_reason = reply, up, done_reason
        self.chats: list[dict] = []
        self.lock = threading.Lock()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if not self.up:
            raise httpx.ConnectError("refused", request=request)
        path = request.url.path
        if path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "gpt-oss:20b", "model": "gpt-oss:20b"}]})
        if path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": "gpt-oss:20b", "size": 14 * 2**30,
                                                        "size_vram": 14 * 2**30, "context_length": 4096}]})
        if path == "/api/chat":
            body = json.loads(request.content)
            with self.lock:
                self.chats.append(body)
            content = self.reply(body) if callable(self.reply) else self.reply
            return httpx.Response(200, json={"message": {"role": "assistant", "content": content},
                                             "done_reason": self.done_reason, "prompt_eval_count": 500,
                                             "eval_count": 50, "eval_duration": 250_000_000})
        return httpx.Response(404)


class FakeCloud:
    name = "claude_code"

    def __init__(self, reply="CLOUD"):
        self.reply, self.calls = reply, []

    def call(self, prompt, max_tokens, effort, schema):
        self.calls.append(prompt)
        return self.reply(prompt, schema) if callable(self.reply) else self.reply


def make_llm(fake, cloud=None, learn=False, **local):
    from job_agent.inference.router import LocalRouter
    from job_agent.profile.llm import LLM
    local.setdefault("tasks", ["classify", "choose", "legal", "judge", "generate", "cover_letter"])
    local.setdefault("when_cloud_limited", [])
    local.setdefault("allow_submitted_tasks", True)
    cfg = LlmSettings(backend="api", fallback="none", local=LocalLlmSettings(**local))
    llm = LLM(cfg, 100)
    llm.backend = cloud
    llm.local = LocalRouter(cfg.local, httpx.MockTransport(fake))
    llm.cache_days = cfg.local.cache_days if cfg.local.cache else 0
    llm.fallback_to_cloud = cfg.local.fallback_to_cloud
    # learning off unless a test asks for it, so no random spot check or background run changes the counts
    llm.learn = cfg.local.learning.model_copy(update={"shadow_cloud_rate": 0.0}) if learn else None
    llm.judge = lambda q, a: None  # the relevance check is tested in test_vet.py
    return llm


# ------------------------------------------------------------------ schema check
def test_schema_errors():
    from job_agent.inference.schema import errors, parse
    sch = {"type": "object", "additionalProperties": False, "required": ["score", "level"],
           "properties": {"score": {"type": "integer", "minimum": 0, "maximum": 100},
                          "level": {"type": "string", "enum": ["entry", "mid"]}}}
    assert errors({"score": 80, "level": "entry"}, sch) == []
    assert errors({"score": 180, "level": "entry"}, sch)
    assert errors({"score": 80, "level": "boss"}, sch)
    assert errors({"score": 80}, sch)
    assert errors({"score": 80, "level": "entry", "extra": 1}, sch)
    assert errors({"score": True, "level": "entry"}, sch)
    assert parse('Sure: {"a": 1} done') == {"a": 1} and parse("nope") is None


# ------------------------------------------------------------------ GPU queue
def test_scheduler_bounds_concurrency_and_runs_by_priority():
    from job_agent.inference.scheduler import GpuScheduler
    sch = GpuScheduler(concurrency=1, max_queue=10)
    gate = threading.Event()
    active, peak, order = [0], [0], []
    lock = threading.Lock()

    def work(tag):
        def fn():
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            if tag == "first":
                gate.wait(5)
            with lock:
                active[0] -= 1
                order.append(tag)
            return tag
        return fn

    t0 = threading.Thread(target=lambda: sch.run(work("first"), priority=5))
    t0.start()
    time.sleep(0.1)
    ths = [threading.Thread(target=lambda p=p, tag=tag: sch.run(work(tag), priority=p))
           for p, tag in ((8, "background"), (0, "form-answer"), (5, "scoring"))]
    for th in ths:
        th.start()
        time.sleep(0.05)
    assert sch.depth == 3
    gate.set()
    for th in [t0] + ths:
        th.join(5)
    assert peak[0] == 1
    assert order == ["first", "form-answer", "scoring", "background"]


def test_scheduler_backpressure_deadline_and_dedup():
    from job_agent.inference.scheduler import Busy, GpuScheduler
    sch = GpuScheduler(concurrency=1, max_queue=1)
    gate = threading.Event()
    holder = threading.Thread(target=lambda: sch.run(lambda: gate.wait(5)))
    holder.start()
    time.sleep(0.05)
    waiter_err = []
    waiter = threading.Thread(target=lambda: _catch(waiter_err, lambda: sch.run(lambda: 1, wait_seconds=0.3)))
    waiter.start()
    time.sleep(0.05)
    with pytest.raises(Busy):  # queue full: refused at once
        sch.run(lambda: 1)
    waiter.join(2)
    assert waiter_err and isinstance(waiter_err[0], Busy)  # waited past its deadline
    gate.set()
    holder.join(2)

    runs = []
    slow = lambda: (runs.append(1), time.sleep(0.2), "same")[2]
    out = []
    ths = [threading.Thread(target=lambda: out.append(sch.run(slow, key="k")[0])) for _ in range(3)]
    for th in ths:
        th.start()
    for th in ths:
        th.join(3)
    assert out == ["same"] * 3 and len(runs) == 1


def _catch(bucket, fn):
    try:
        fn()
    except Exception as e:
        bucket.append(e)


# ------------------------------------------------------------------ routing
def test_local_answers_structured_task_then_cache(profile):
    from job_agent.inference import store
    fake = FakeOllama(reply='{"choice": "Yes"}')
    cloud = FakeCloud()
    llm = make_llm(fake, cloud)
    fld = Field("q", "Are you willing to work onsite?", "radio", options=["Yes", "No"])
    assert llm.choose(fld, CTX, profile) == "Yes"
    assert llm.last_used == "local" and not cloud.calls
    body = fake.chats[0]
    assert body["options"]["num_ctx"] == 8192 and body["think"] == "low" and body["format"]["required"] == ["choice"]
    assert body["keep_alive"] == "30m" and body["stream"] is False
    assert llm.choose(fld, CTX, profile) == "Yes" and llm.last_used == "cache" and len(fake.chats) == 1
    s = store.summary(1)
    assert s["local_answers"] == 1 and s["cache_hits"] == 1 and s["cloud_answers"] == 0


def test_invalid_local_json_falls_back_to_cloud(profile):
    from job_agent.inference import store
    fake = FakeOllama(reply='{"choice": "Maybe"}')  # not one of the options
    cloud = FakeCloud(reply='{"choice": "No"}')
    llm = make_llm(fake, cloud)
    assert llm.choose(Field("q", "Do you need a visa?", "radio", options=["Yes", "No"]), CTX, profile) == "No"
    assert len(cloud.calls) == 1 and llm.last_used == "claude"
    s = store.summary(1)
    assert s["validation_failures"] == 1 and s["fallbacks"] == 1 and s["fallback_rate"] == 1.0


def test_cut_off_or_down_model_falls_back(profile):
    cloud = FakeCloud(reply='{"choice": "No"}')
    fld = Field("q", "Q?", "radio", options=["Yes", "No"])
    assert make_llm(FakeOllama(reply='{"choice": "Yes"}', done_reason="length"), cloud).choose(fld, CTX, profile) == "No"
    down = FakeOllama(up=False)
    llm = make_llm(down, cloud)
    assert llm.choose(fld, CTX, profile) == "No" and not down.chats
    assert not llm.local.status()["healthy"]


def test_fallback_can_be_turned_off(profile):
    cloud = FakeCloud(reply='{"choice": "No"}')
    llm = make_llm(FakeOllama(reply="garbage"), cloud, fallback_to_cloud=False)
    assert llm.choose(Field("q", "Q?", "radio", options=["Yes", "No"]), CTX, profile) is None and not cloud.calls


def test_tasks_not_listed_stay_on_cloud(profile):
    fake = FakeOllama()
    cloud = FakeCloud(reply="Tailored")
    llm = make_llm(fake, cloud)
    assert llm.call("tailor this", task="tailor") == "Tailored" and not fake.chats
    assert llm.call("anything", task="other") == "Tailored" and not fake.chats


def test_prompt_too_long_for_context_goes_to_cloud(profile):
    fake = FakeOllama()
    cloud = FakeCloud(reply="from cloud")
    llm = make_llm(fake, cloud, num_ctx=1024)
    assert llm.call("x" * 20000, task="generate") == "from cloud" and not fake.chats


def test_local_gets_compact_prompt_cloud_gets_full(profile):
    fake = FakeOllama(reply="NO_ANSWER")  # local declines: the cloud gets the full prompt
    cloud = FakeCloud(reply="I like C++ and Python work.")
    llm = make_llm(fake, cloud)
    profile.resume_text = "R" * 9000
    assert llm.generate(Field("q", "Why this role?", "textarea"), CTX, profile) == "I like C++ and Python work."
    local_prompt = fake.chats[0]["messages"][1]["content"]
    assert "R" * 1600 not in local_prompt and "R" * 9000 in cloud.calls[0]


def test_ungrounded_local_text_goes_to_cloud(profile):
    from job_agent.inference import store
    fake = FakeOllama(reply="I have run Kubernetes clusters at Globex for 5 years.")
    cloud = FakeCloud(reply="I built a C++ market data handler at Acme Trading.")
    llm = make_llm(fake, cloud)
    out = llm.generate(Field("q", "Tell us about your experience.", "textarea"), CTX, profile)
    assert out == "I built a C++ market data handler at Acme Trading." and llm.last_reject
    assert store.summary(1)["validation_failures"] == 1


def test_grounded_local_text_is_used(profile):
    fake = FakeOllama(reply="At Acme Trading I built a C++ market data handler. That is close to what Example Co does.")
    cloud = FakeCloud()
    llm = make_llm(fake, cloud)
    out = llm.generate(Field("q", "Why Example Co?", "textarea"), CTX, profile)
    assert out.startswith("At Acme Trading") and not cloud.calls and llm.last_used == "local"


def test_grounding_rules(profile):
    from job_agent.inference.grounding import issue
    from job_agent.profile.llm import _facts
    prompt = f"<candidate_facts>{_facts(profile)}</candidate_facts><job_posting>Example Co uses Rust.</job_posting>"
    assert issue("I wrote Python tooling that cut deploy time by 40%.", prompt) is None
    assert "technology" in issue("I have built services in Rust.", prompt)
    assert "numbers" in issue("I improved latency by 73%.", prompt)
    assert "name" in issue("I interned at Initech last year.", prompt)
    assert issue("I parsed Gits and wrote tools for PDFs.", prompt.replace("Rust", "PDF")) is None  # plurals of known words


def test_local_covers_cloud_limit_only_when_configured(profile, monkeypatch):
    from job_agent.profile import llm as llm_mod
    fake = FakeOllama()
    cloud = FakeCloud()
    monkeypatch.setattr(llm_mod, "limit_state", lambda name="claude": {"until": "2999-01-01T00:00:00+00:00", "reason": "x"})
    llm = make_llm(fake, cloud)
    assert llm.waiting()  # cloud out, local not asked to cover: pause as before
    llm2 = make_llm(fake, cloud, when_cloud_limited=["generate"])
    assert llm2.waiting() is None


def test_remote_endpoint_refused_and_env_switch(monkeypatch):
    from job_agent.inference.ollama import Ollama, OllamaError, is_loopback
    from job_agent.inference.router import get_router
    assert is_loopback("http://127.0.0.1:11434") and is_loopback("http://localhost:11434") and is_loopback("http://[::1]:1")
    assert not is_loopback("http://100.64.1.2:11434")
    with pytest.raises(OllamaError):
        Ollama(LocalLlmSettings(endpoint="http://0.0.0.0:11434"))
    assert get_router(LocalLlmSettings()) is None  # tests run with JOB_AGENT_LOCAL_LLM=off
    monkeypatch.delenv("JOB_AGENT_LOCAL_LLM")
    assert get_router(LocalLlmSettings(enabled=False)) is None
    assert get_router(LocalLlmSettings(endpoint="http://10.0.0.5:11434")) is None


def test_inference_endpoint(monkeypatch):
    from fastapi.testclient import TestClient
    from job_agent.pipeline import Pipeline
    from job_agent.web.app import create_app
    app = create_app(Pipeline())
    c = TestClient(app)
    d = c.get("/api/inference").json()
    assert d["local"] == {"enabled": False} and "cache_hit_rate" in d["usage"] and "system" in d


def test_down_server_is_started_once_and_logged_once(monkeypatch, caplog):
    from job_agent.inference import ollama as ol

    def refuse(req):
        raise httpx.ConnectError("refused", request=req)

    started = []
    monkeypatch.setattr(ol, "start_server", lambda: started.append(1) or True)
    client = ol.Ollama(LocalLlmSettings(), httpx.MockTransport(refuse))
    client._autostart = True  # a test transport normally disables autostart
    caplog.set_level("INFO", logger="job_agent.ollama")
    for _ in range(3):
        assert client.healthy(max_age=0) is False
    assert started == [1]  # at most once per START_EVERY_SECONDS
    assert sum("unavailable" in r.message for r in caplog.records) == 1  # not every check


def test_autostart_off_for_test_transport_and_remote(monkeypatch):
    from job_agent.inference import ollama as ol
    assert ol.Ollama(LocalLlmSettings(), httpx.MockTransport(lambda r: httpx.Response(200)))._autostart is False
    assert ol.Ollama(LocalLlmSettings(endpoint="http://10.0.0.5:11434", allow_remote_endpoint=True))._autostart is False
