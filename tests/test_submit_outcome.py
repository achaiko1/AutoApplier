"""After submit: a dropped code character or an Ashby error banner must not be called 'no confirmation'."""
from datetime import datetime, timezone
from types import SimpleNamespace

from job_agent.apply.worker import ATS, BrowserWorker
from job_agent.models import JobStatus


class _Box:
    def __init__(self, page, i):
        self.page, self.i = page, i

    def fill(self, v):
        if v and self.i == len(self.page.values) - 1 and self.page.drop_last_fill:
            return  # auto-advancing widget loses the last character set with fill()
        self.page.values[self.i] = v[:1]

    def input_value(self):
        return self.page.values[self.i]

    def click(self):
        self.page.focus = self.i

    def count(self):
        return 1

    def is_visible(self):
        return True

    def is_enabled(self):
        return all(self.page.values)


class _Boxes:
    def __init__(self, page):
        self.page = page

    def count(self):
        return len(self.page.values)

    def nth(self, i):
        return _Box(self.page, i)

    @property
    def first(self):
        return _Box(self.page, 0)


class _CodePage:
    def __init__(self, n, drop_last_fill=False):
        self.values = [""] * n
        self.drop_last_fill = drop_last_fill
        self.focus = 0
        self.clicked = []
        self.keyboard = SimpleNamespace(type=self._type)

    def _type(self, text, delay=0):
        for ch in text:
            if self.focus < len(self.values):
                self.values[self.focus] = ch
                self.focus += 1

    def locator(self, sel):
        if sel == "[data-ja-code]":
            return _Boxes(self)
        page = self

        class Btn:
            first = None

            def count(self): return 1 if "Submit" in sel else 0
            def is_visible(self): return True
            def is_enabled(self): return all(page.values)
            def click(self): page.clicked.append(sel)
        b = Btn()
        b.first = b
        return b

    def wait_for_timeout(self, ms):
        pass


def _worker(code):
    w = BrowserWorker.__new__(BrowserWorker)
    w.mailbox = SimpleNamespace(ok=True, wait_for_verification=lambda **k: {"code": code, "from": "mail.example-ats.test"})
    w._job = {"url": "https://boards.greenhouse.io/fictionalco/jobs/1", "company": "FictionalCo",
              "started": datetime.now(timezone.utc), "ctx": None}
    return w


def test_code_character_dropped_by_fill_is_typed_again():
    page = _CodePage(8, drop_last_fill=True)
    res = _worker("Ab3dE6gH")._email_code(page, ATS["greenhouse"])
    assert res is None
    assert "".join(page.values) == "Ab3dE6gH"
    assert page.clicked  # submit was enabled and clicked once the code was complete


def test_code_that_does_not_fit_the_boxes_is_not_left_uncertain():
    page = _CodePage(8)
    res = _worker("Ab3dE6g")._email_code(page, ATS["greenhouse"])
    assert res is not None and res.status == JobStatus.FAILED_RETRYABLE
    assert not page.clicked


class _BannerPage:
    url = "https://jobs.ashbyhq.com/fictionalco/abc/application"
    body = ("Your form needs corrections\nMissing entry for required field: How did you hear about this opportunity?\n"
            "Name\nEmail\nSubmit Application")

    def wait_for_timeout(self, ms): pass
    def inner_text(self, sel): return self.body
    def evaluate(self, js, *a): return []
    def screenshot(self, **k): pass

    def locator(self, sel):
        return SimpleNamespace(count=lambda: 0)


def test_ashby_error_banner_is_needs_review_not_uncertain():
    w = _worker("x")
    w.mailbox = None
    w._captcha_visible = lambda page: False
    page = _BannerPage()
    res = w._verify(page, ATS["ashby"], page.url, "shot.png", [], False, "resume:original")
    assert res.status == JobStatus.NEEDS_REVIEW
    assert any("How did you hear" in q["label"] for q in res.questions)
