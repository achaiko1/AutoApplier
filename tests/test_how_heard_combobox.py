"""A 'How did you hear about X?' dropdown that filters on typed text and has no option worded like the
default answer used to fail on every try (Needs you, 'widget not fillable')."""


class _Opts:
    def __init__(self, page):
        self.page = page

    def all_inner_texts(self):
        q = self.page.typed.lower()
        return [o for o in self.page.options if q in o.lower()]

    def nth(self, i):
        page = self.page

        class _O:
            def click(self_inner):
                page.picked = self.all_inner_texts()[i]
        return _O()


class _Box:
    def __init__(self, page):
        self.page = page
        self.first = self

    def click(self):
        pass

    def fill(self, text):
        self.page.typed = text


class _Keyboard:
    def press(self, key):
        pass


class _Page:
    def __init__(self, options):
        self.options, self.typed, self.picked = options, "", None
        self.keyboard = _Keyboard()

    def locator(self, sel):
        return _Opts(self) if "role=option" in sel else _Box(self)

    def wait_for_timeout(self, ms):
        pass


def test_how_heard_combobox_picks_from_full_list_when_typed_answer_matches_nothing(profile):
    from job_agent.apply.worker import BrowserWorker
    from job_agent.profile.answers import AnswerEngine, Field
    w = BrowserWorker(profile, AnswerEngine(profile))
    page = _Page(["LinkedIn", "Indeed", "Referral", "Other"])
    f = Field(key="q1", label="How did you hear about Examplesoft?", type="combobox", required=True)
    assert w._fill(page, f, "Company website") is True
    assert page.picked == "Other"


def test_other_comboboxes_still_fail_when_nothing_matches(profile):
    from job_agent.apply.worker import BrowserWorker
    from job_agent.profile.answers import AnswerEngine, Field
    w = BrowserWorker(profile, AnswerEngine(profile))
    page = _Page(["Alpha", "Beta"])
    f = Field(key="q2", label="Favorite team", type="combobox", required=True)
    assert w._fill(page, f, "Gamma") is False
    assert page.picked is None
