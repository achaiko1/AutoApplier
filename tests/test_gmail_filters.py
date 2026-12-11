def test_setup_with_empty_gmail_answers(monkeypatch):
    from job_agent.tracking import gmail_filters as gf

    class R:
        def __init__(self, data=None, content=None):
            self._d, self.content = data, content if content is not None else (b"{}" if data is not None else b"")

        def raise_for_status(self):
            pass

        def json(self):
            if self._d is None:
                raise ValueError("empty")
            return self._d

    calls = []

    class S:
        def get(self, url, **k):
            return R()  # Gmail: empty body (no labels / filters / messages yet)

        def post(self, url, json=None, **k):
            calls.append(url)
            return R({"id": "L1"})

    monkeypatch.setattr(gf, "_session", lambda: S())
    out = gf.setup()
    assert [o["filter"] for o in out] == ["created", "created"] and all(o["moved_from_inbox"] == 0 for o in out)
