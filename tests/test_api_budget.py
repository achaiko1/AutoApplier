def test_api_budget_and_rotation(data_dir):
    from job_agent.usage import api_take, api_used, rotate
    assert all(api_take("demo", 3) for _ in range(3))
    assert not api_take("demo", 3) and api_used("demo") == 3
    items = list("abcde")
    assert rotate("r", items, 2) == ["a", "b"]
    assert rotate("r", items, 2) == ["c", "d"]
    assert rotate("r", items, 2) == ["e", "a"]


def test_jooble_stays_under_budget(data_dir, monkeypatch):
    from job_agent.sources.boards import Jooble
    monkeypatch.setenv("JOOBLE_API_KEY", "placeholder")
    calls = []

    class H:
        def post_json(self, url, json):
            calls.append(json)
            return {"jobs": []}

    class Ctx:
        http = H()
        title_filter = staticmethod(lambda t: True)
    for _ in range(20):
        list(Jooble(Ctx(), {}).fetch())
    assert len(calls) == Jooble.DAILY_CAP
    assert sum(c["location"] == "New York, NY" for c in calls) > len(calls) / 2
