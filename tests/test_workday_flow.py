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
