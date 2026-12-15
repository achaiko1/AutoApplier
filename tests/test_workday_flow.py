"""Workday wizard routing with a stubbed page (no network)."""
from types import SimpleNamespace

from job_agent.apply.workday import WorkdayFlow
from job_agent.models import JobStatus


def _flow(steps, visible):
    f = WorkdayFlow.__new__(WorkdayFlow)
    f.w = SimpleNamespace(_captcha_visible=lambda p: False)
    f.page, f.filled, f.unresolved, f.account, f.live = None, [], [], None, True
    it = iter(steps)
    f._settle = lambda ms=0: None
    f._step = lambda: next(it, "Review")
    f._body = lambda: ""
    f._visible = lambda aid: aid in visible
    f._landmarks = lambda: "ids=x"
    f._fill_page = lambda step: None
    f._next = lambda: True
    f._resume_and_history = lambda: None
    return f


def test_account_step_inside_wizard_signs_in():
    f = _flow(["Create Account/Sign In", "My Information", "Review"], set())
    calls = []

    def sign_in(force=False):
        calls.append(force)
        f._visible = lambda aid: False
        return None
    f._sign_in = sign_in
    f._review = lambda: "reviewed"
    assert f._wizard() == "reviewed" and calls == [True]


def test_account_page_that_never_clears_gives_up_with_details():
    f = _flow(["Create Account/Sign In"] * 14, {"signInLink"})
    f._sign_in = lambda force=False: None
    r = f._wizard()
    assert r.status == JobStatus.FAILED_RETRYABLE and "ids=x" in r.reason


def test_cloudflare_security_page_is_a_bot_check():
    f = _flow(["", ""], set())
    f._body = lambda: "workday Security Check\nVerify you are human\nCLOUDFLARE Privacy Help Support ID: x"
    r = f._wizard()
    assert r.status == JobStatus.BLOCKED and "CAPTCHA" in r.reason


def test_turnstile_box_counts_as_visible_challenge():
    from job_agent.apply.verification import challenge_visible

    class El:
        def bounding_box(self): return {"x": 490, "y": 388, "width": 300, "height": 65}
        def is_visible(self): return True
        def evaluate(self, js): return True

    class Loc:
        def __init__(self, hit): self.hit = hit
        def count(self): return 1 if self.hit else 0
        def nth(self, i): return El()

    class Page:
        viewport_size = {"width": 1280, "height": 1800}
        def locator(self, sel): return Loc("cloudflare" in sel)
    assert challenge_visible(Page())


def test_cloudflare_error_page_is_rested_like_a_bot_check():
    f = _flow(["", ""], set())
    f._body = lambda: "Sorry, you have been blocked\nYou are unable to access myworkdayjobs.com\nCloudflare Ray ID: 8f1a2b3c4d5e6f70"
    r = f._wizard()
    assert r.status == JobStatus.BLOCKED and "bot check" in r.reason
