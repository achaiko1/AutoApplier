"""A 429 skips the board and rests it, instead of stalling discovery."""
import httpx
import pytest

from job_agent import http as http_mod
from job_agent.http import Http, RateLimited


def _client(handler):
    h = Http(rps_per_host=1000)
    h.client = httpx.Client(transport=httpx.MockTransport(handler))
    return h


def test_429_raises_fast_and_cools_host(monkeypatch):
    slept = []
    monkeypatch.setattr(http_mod.time, "sleep", lambda s: slept.append(s))
    calls = []

    def handler(req):
        calls.append(req.url.host)
        return httpx.Response(429, headers={"retry-after": "120"})

    h = _client(handler)
    with pytest.raises(RateLimited) as ei:
        h.get_json("https://a.example/x")
    assert not ei.value.cooling
    assert all(s <= 5 for s in slept)  # never sits on a long retry-after
    n = len(calls)
    slept.clear()
    with pytest.raises(RateLimited):
        h.get_json("https://a.example/y")
    assert slept and max(slept) <= 121 and len(calls) > n  # waits out the short rest, then asks again
    assert h._slow["a.example"] > 1  # and asks that host less often from now on
    # Other hosts are unaffected.
    h.client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": 1})))
    assert h.get_json("https://b.example/z") == {"ok": 1}


def test_short_429_retries_once(monkeypatch):
    monkeypatch.setattr(http_mod.time, "sleep", lambda s: None)
    seq = iter([httpx.Response(429, headers={"retry-after": "1"}), httpx.Response(200, json={"ok": 2})])
    h = _client(lambda r: next(seq))
    assert h.get_json("https://c.example/") == {"ok": 2}


def test_board_source_skips_rate_limited_board(monkeypatch, tmp_path):
    from job_agent import usage
    from job_agent.sources import ats

    store = {}
    monkeypatch.setattr(usage, "get_value", lambda k, d=None: store.get(k, d))
    monkeypatch.setattr(usage, "set_value", lambda k, v: store.__setitem__(k, v))

    class Ctx:
        stats = {}

    class Src(ats._BoardSource):
        id = "fake"
        ats_name = "fake"
        own_host = True

        def __init__(self):
            self.ctx = Ctx()
            self.options = {}
            self.seen = []

        def boards(self):
            return [{"slug": "busy"}, {"slug": "fine"}]

        def fetch_board(self, slug, name):
            self.seen.append(slug)
            if slug == "busy":
                req = httpx.Request("GET", "https://busy.example")
                raise RateLimited("429", request=req, response=httpx.Response(429, request=req))
            yield f"job-{slug}"

    s = Src()
    assert list(s.fetch()) == ["job-fine"]
    assert "fake:busy" in store["board_cooldown"]
    assert Ctx.stats["fake"]["rate_limited"] == 1
    s2 = Src()
    assert list(s2.fetch()) == ["job-fine"]
    assert s2.seen == ["fine"]  # the resting board is skipped on the next run
    assert Ctx.stats["fake"]["cooling_down"] == 1


def test_shared_api_429_skips_only_that_board(monkeypatch):
    from job_agent import usage
    from job_agent.sources import ats

    store = {}
    monkeypatch.setattr(usage, "get_value", lambda k, d=None: store.get(k, d))
    monkeypatch.setattr(usage, "set_value", lambda k, v: store.__setitem__(k, v))

    class Ctx:
        stats = {}

    class Src(ats._BoardSource):
        id = "shared"
        ats_name = "shared"

        def __init__(self):
            self.ctx = Ctx()
            self.options = {}

        def boards(self):
            return [{"slug": "a"}, {"slug": "b"}, {"slug": "c"}]

        def fetch_board(self, slug, name):
            if slug == "a":
                req = httpx.Request("GET", "https://api.example")
                raise RateLimited("429", request=req, response=httpx.Response(429, request=req))
            yield slug

    assert list(Src().fetch()) == ["b", "c"]
    assert not store.get("board_cooldown")  # no long rest for a board on a shared API
