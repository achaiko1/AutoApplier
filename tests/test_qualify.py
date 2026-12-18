import pytest

from job_agent.config import LocationSettings, SenioritySettings, Settings
from job_agent.qualify.eligibility import evaluate, required_years
from job_agent.qualify.titles import TitleMatcher


@pytest.fixture(scope="module")
def tm():
    s = Settings()
    return TitleMatcher(s.titles.families or None, s.titles.exclude_keywords or None)


@pytest.mark.parametrize("title", [
    "Software Engineer", "Software Engineer, New Grad", "Junior Backend Engineer", "C++ Developer",
    "Software Engineer I", "Associate Software Engineer", "AI Engineer", "Full Stack Engineer",
    "Software Engineer II",
])
def test_target_titles_match(tm, title):
    m = tm.match(title)
    assert m.family is not None and not m.excluded_by, (title, m)


@pytest.mark.parametrize("title", [
    "Senior Software Engineer", "Staff Engineer", "Principal Software Engineer", "Engineering Manager",
    "Software Engineer 3", "Software Engineer III", "Director of Engineering", "Account Executive",
])
def test_senior_or_unrelated_titles_rejected(tm, title):
    m = tm.match(title)
    assert m.family is None or m.excluded_by, (title, m)


@pytest.mark.parametrize("text,req", [
    ("Requirements: 2+ years of experience in software development.", 2),
    ("You have 0-2 years of professional experience.", 0),
    ("Minimum of three years of experience with Python.", 3),
    ("Our founder spent 18 years at Google before starting the company.", None),
    ("The firm was founded 20 years ago in Chicago.", None),
    ("We have been building for 10 years.", None),
])
def test_required_years(text, req):
    assert required_years(text)[0] == req


def test_stretch_two_to_three_years_allowed(tm):
    d = "Requirements: 3+ years of experience building backend services."
    e = evaluate("Software Engineer", tm.match("Software Engineer"), d, None, SenioritySettings())
    assert e.eligible, e.reasons


def test_five_years_rejected(tm):
    d = "Requirements: 5+ years of experience building backend services."
    e = evaluate("Software Engineer", tm.match("Software Engineer"), d, None, SenioritySettings())
    assert not e.eligible


def test_clearance_required_rejected(tm, profile):
    d = "Must hold an active TS/SCI security clearance."
    e = evaluate("Software Engineer", tm.match("Software Engineer"), d, None, SenioritySettings(), profile)
    assert not e.eligible


# ---------------------------------------------------------------- geography
@pytest.fixture(scope="module")
def geo():
    from job_agent.qualify.geo import Geocoder
    return Geocoder(db=None, online=False)


def _loc():
    from job_agent.config import ConfigStore
    return ConfigStore().settings().location


@pytest.mark.parametrize("loc,prio", [
    ("New York, NY", 1), ("Manhattan, New York", 1), ("Jersey City, NJ", 2), ("Hoboken, NJ", 2),
    ("Stamford, CT", 3),
])
def test_location_priorities(geo, loc, prio):
    from job_agent.qualify.geo import evaluate_location
    r = evaluate_location(loc, None, "", _loc(), geo)
    assert r.priority == prio, (loc, r)


def test_remote_us_is_priority_four(geo):
    from job_agent.qualify.geo import evaluate_location
    r = evaluate_location("Remote - US", "remote", "", _loc(), geo)
    assert r.priority == 4 and not r.excluded


def test_far_onsite_not_preferred(geo):
    from job_agent.qualify.geo import evaluate_location
    r = evaluate_location("San Francisco, CA", None, "", _loc(), geo)
    assert r.priority is None or r.priority > 4 or r.excluded


def test_non_us_excluded(geo):
    from job_agent.qualify.geo import evaluate_location
    r = evaluate_location("London, United Kingdom", None, "", _loc(), geo)
    assert r.excluded or r.priority is None


def test_intermediate_title_rejected(tm):
    e = evaluate("Intermediate Backend Engineer", tm.match("Intermediate Backend Engineer"), "Build APIs.", None,
                 SenioritySettings())
    assert not e.eligible and any("mid-level" in r for r in e.reasons)


def test_senior_signals_in_description_rejected(tm):
    d = ("You will provide technical leadership, mentor junior engineers and bring a proven track record "
         "of shipping distributed systems.")
    e = evaluate("Software Engineer", tm.match("Software Engineer"), d, None, SenioritySettings())
    assert not e.eligible


def test_entry_signal_beats_senior_words(tm):
    d = "New grad role. You will learn from a tech lead and grow with mentorship of junior engineers."
    e = evaluate("Software Engineer", tm.match("Software Engineer"), d, None, SenioritySettings())
    assert e.eligible, e.reasons


def test_workday_urls_and_locations():
    from job_agent.qualify.geo import _workday_style
    from job_agent.sources.base import parse_ats_url
    assert parse_ats_url("https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/New-York---New-York/SWE_R123") == \
        ("workday", "acme/wd5/Careers", "R123")
    assert _workday_style("New York - New York") == "New York, NY"
    assert _workday_style("USA - New Jersey - Jersey City") == "Jersey City, NJ"
    assert _workday_style("Hoboken, NJ") == "Hoboken, NJ"


def test_evergreen_posting_on_employer_board_not_age_rejected(geo, profile):
    from datetime import datetime, timedelta, timezone
    from job_agent.qualify.scoring import Qualifier
    st = Settings()
    st.freshness.process_older = False
    q = Qualifier(st, profile, geo)
    old = datetime.now(timezone.utc) - timedelta(days=400)
    kw = dict(title="Software Engineer, New Grad", description="Entry level role. C++ and Python.",
              location="New York, NY", workplace_type="onsite", employment_type="Full-time", posted_at=old)
    stale = q.qualify(**kw)
    assert any("days ago" in r for r in stale.reasons)
    live = q.qualify(**kw, live_on_employer_board=True)
    assert not any("days ago" in r for r in live.reasons)


def test_later_graduating_class_only(profile):
    from job_agent.config import Education
    from job_agent.qualify.eligibility import later_grad_class
    p = profile.model_copy(update={"education": [Education(school="U", graduation="2026-05")]})
    assert later_grad_class("Software Engineer (C++ or Python) - 2027 Grads", "", p) == 2027
    assert later_grad_class("Software Engineer - New Grad", "You are a student graduating in the spring of 2027.", p) == 2027
    assert later_grad_class("Junior Developer", "0-2 years, must be graduating by Jul 2027 or prior", p) is None
    assert later_grad_class("New Grad 2027", "Open to recent graduates and the class of 2026.", p) is None
    assert later_grad_class("Engineer", "apply for the entering class of 2028", p) is None


@pytest.mark.parametrize("loc", ["New York, London, Singapore", "Chicago, New York, London", "Seattle, New York City",
                                 "San Francisco, CA, New York, NY, Portland, OR"])
def test_comma_separated_city_lists(geo, loc):
    from job_agent.qualify.geo import evaluate_location
    r = evaluate_location(loc, None, "", _loc(), geo)
    assert r.priority == 1 and not r.excluded, (loc, r)


def test_remote_posting_located_in_united_states(geo):
    from job_agent.qualify.geo import evaluate_location
    r = evaluate_location("United States", "remote", "", _loc(), geo)
    assert r.priority == 4 and not r.excluded


@pytest.mark.parametrize("title,loc,desc,salary,ok", [
    ("Software Engineer, New Grad", "United States", "Entry level. Python.", None, True),
    ("Junior Backend Engineer", "USA", "Entry level. Python.", None, True),
    ("Software Engineer I - Remote", "Creve Coeur, MO", "Entry level. Python.", None, True),
    ("Software Engineer I | Germany | Remote", "Germany (Remote)", "Entry level. Python.", None, False),
    ("Software Engineer I - Remote", "Berlin, Germany", "Entry level. Python.", None, False),
    ("Junior Software Engineer", "Remote - Canada", "Entry level. Python. Work from anywhere.", "$90,000", False),
    ("Junior Software Engineer", "Worldwide", "Entry level. Python. Work from anywhere.", "$60,000 - $80,000", True),
    ("Junior Software Engineer", "Worldwide", "Entry level. Python. Work from anywhere.", "$30,000", False),
    ("Junior Software Engineer", "Worldwide", "Entry level. Python. Work from anywhere.", "CA$90,000", False),
    ("(Junior) Embedded Software Engineer (m/w/d)", "Karlsruhe, Baden-Württemberg, München, Bavaria",
     "Entry level. Python.", None, False),
    ("Junior Software Engineer", "München, Karlsruhe", "Entry level. Python.", None, False),
])
def test_remote_roles_stay_in_reach_of_the_us(geo, profile, title, loc, desc, salary, ok):
    from job_agent.qualify.scoring import Qualifier
    st = Settings()
    q = Qualifier(st, profile, geo)
    res = q.qualify(title=title, description=desc, location=loc, workplace_type=None, employment_type="Full-time",
                    posted_at=None, live_on_employer_board=True, salary=salary)
    assert (not any("outside target areas" in r for r in res.reasons)) == ok, (loc, res.reasons, res.geo_label)
