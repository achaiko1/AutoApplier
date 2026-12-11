"""Google Jobs via SerpApi: quota-sized runs, round-robin coverage, keys never logged."""
import logging

from job_agent.config import Settings
from job_agent.sources.aggregators import GoogleJobs
from job_agent.sources.base import SourceContext


class FakeHttp:
    def __init__(self, left=300):
        self.calls, self.left = [], left

    def get_json(self, url, params=None):
        self.calls.append((url, dict(params or {})))
        if url.endswith("account.json"):
            return {"total_searches_left": self.left}
        n = len(self.calls)
        return {"jobs_results": [{"title": "Software Engineer", "company_name": f"Co{n}", "job_id": f"j{n}",
                                  "apply_options": [{"link": f"https://boards.greenhouse.io/co{n}/jobs/{n}"}]}],
                "serpapi_pagination": {"next_page_token": "t"}}


def _src(tmp_path, monkeypatch, left=300):
    monkeypatch.setenv("JOB_AGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SERPAPI_API_KEY", "secret123")
    http = FakeHttp(left)
    ctx = SourceContext(http=http, store=None, settings=Settings())
    return GoogleJobs(ctx, {"max_pages": 3}), http


def test_runs_sized_to_quota_and_rotate(tmp_path, monkeypatch):
    src, http = _src(tmp_path, monkeypatch, left=3000)
    jobs = list(src.fetch())
    searches = [p for u, p in http.calls if u.endswith("search.json")]
    assert jobs and 1 <= len(searches) <= 3000
    first = {p["q"] for p in searches}
    http.calls.clear()
    list(src.fetch())
    second = {p["q"] for u, p in http.calls if u.endswith("search.json")}
    assert second and (second != first or len(first) == len(GoogleJobs.QUERIES))


def test_never_spends_past_the_monthly_quota(tmp_path, monkeypatch):
    src, http = _src(tmp_path, monkeypatch, left=5)
    list(src.fetch())
    assert len([1 for u, _ in http.calls if u.endswith("search.json")]) <= 5


def test_remote_pass_uses_work_from_home(tmp_path, monkeypatch):
    src, http = _src(tmp_path, monkeypatch, left=100000)
    src.options["max_pages"] = 1
    for _ in range(4):
        list(src.fetch())
    assert any(p.get("ltype") == "1" and p.get("location") == "United States" for _, p in http.calls)


def test_keys_redacted_in_logs(tmp_path):
    from job_agent.redact import RedactFilter, redact, scrub_logs
    assert "secret123" not in redact("GET https://serpapi.com/search.json?q=x&api_key=secret123&hl=en")
    rec = logging.LogRecord("httpx", logging.INFO, "", 0, "GET %s", ("https://x/?api_key=secret123",), None)
    RedactFilter().filter(rec)
    assert "secret123" not in rec.getMessage()
    f = tmp_path / "job_agent.log"
    f.write_text("old line api_key=secret123&hl=en\n", encoding="utf-8")
    assert scrub_logs(tmp_path) == 1 and "secret123" not in f.read_text()
