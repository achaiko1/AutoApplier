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


class _DateLoc:
    """A Workday date input behind its display overlay: a normal click times out, a forced one works."""
    def __init__(self, log): self.log = log
    @property
    def first(self): return self
    def count(self): return 1
    def click(self, timeout=None, force=False):
        if not force:
            raise TimeoutError("Locator.click: Timeout 30000ms exceeded.")
        self.log.append("click")
    def type(self, val, timeout=None): self.log.append(val)


def test_date_behind_overlay_does_not_end_the_application():
    from datetime import date
    typed = []
    f = WorkdayFlow.__new__(WorkdayFlow)
    f.page = SimpleNamespace(locator=lambda sel: _DateLoc(typed))
    f._fill_date(3, date(2026, 1, 2))
    assert [t for t in typed if t != "click"] == ["01", "02", "2026"]


def test_date_field_that_never_takes_a_click_is_skipped_not_fatal():
    from datetime import date

    class Stuck(_DateLoc):
        def click(self, timeout=None, force=False): raise TimeoutError("Locator.click: Timeout 30000ms exceeded.")
        def evaluate(self, js): raise TimeoutError("detached")
        def type(self, val, timeout=None): raise TimeoutError("Locator.type: Timeout")
    f = WorkdayFlow.__new__(WorkdayFlow)
    f.page = SimpleNamespace(locator=lambda sel: Stuck([]))
    f._fill_date(0, date(2026, 1, 2))  # must not raise


def test_workday_cloudflare_error_automation_id_is_a_block_page():
    f = WorkdayFlow.__new__(WorkdayFlow)
    hits = SimpleNamespace(count=lambda: 1)
    none = SimpleNamespace(count=lambda: 0)
    f.page = SimpleNamespace(locator=lambda sel: hits if "data-automation-id=cloudflare_error" in sel else none)
    f._body = lambda: ""
    assert f._cf_error()


class _Input:
    def __init__(self, value=""): self.value = value
    def is_visible(self): return True
    def input_value(self): return self.value
    def fill(self, v): self.value = v


class _Inputs:
    def __init__(self, items): self.items = items
    def count(self): return len(self.items)
    def nth(self, i): return self.items[i]


def _blank_job_flow(titles, comps):
    f = WorkdayFlow.__new__(WorkdayFlow)
    f.filled = []
    f.page = SimpleNamespace(locator=lambda sel: _Inputs(titles if "jobTitle" in sel else comps))
    return f


def test_prefilled_experience_panel_with_blank_job_title_gets_filled():
    """Workday's resume parse made the panels but left Job Title empty: 'The field Job Title is required'."""
    titles = [_Input(""), _Input("")]
    comps = [_Input("Northwind Widgets Inc."), _Input("")]
    exp = [SimpleNamespace(title="Software Intern", company="Acme Rockets"),
           SimpleNamespace(title="Junior Developer", company="Northwind Widgets")]
    _blank_job_flow(titles, comps)._fill_blank_jobs(exp)
    assert titles[0].value == "Junior Developer"  # matched by the parsed company, not by position
    assert comps[0].value == "Northwind Widgets Inc."  # parsed value left as is
    assert (titles[1].value, comps[1].value) == ("Junior Developer", "Northwind Widgets")  # by position


def test_experience_panel_for_unknown_company_is_left_alone():
    titles, comps = [_Input("")], [_Input("Some Other Co")]
    _blank_job_flow(titles, comps)._fill_blank_jobs([SimpleNamespace(title="Junior Developer",
                                                                     company="Northwind Widgets")])
    assert titles[0].value == ""
