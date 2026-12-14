"""Jobs on sites that often show bot checks move to another of the same employer's forms."""
import json

from job_agent.models import JobStatus


def _pipeline(profile):
    from job_agent.config import ConfigStore
    from job_agent.db import DB
    from job_agent.pipeline import Pipeline

    store = ConfigStore()
    store.save_profile(profile)
    db = DB()
    return Pipeline(store=store, db=db), db, store


def _job(db, company, title, ats, slug, jid, status="QUALIFIED", dup=None, extra=None):
    from job_agent.db import iso
    from job_agent.models import utcnow
    now = iso(utcnow())
    db.x("INSERT INTO jobs(company, title, status, first_seen_at, updated_at, last_seen_at, url, apply_url, source, "
         "source_job_id, ats, ats_company, ats_job_id, duplicate_of, extra) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
         (company, title, status, now, now, now, f"https://{ats}.example/{slug}/{jid}", "", ats, f"{slug}:{jid}", ats,
          slug, jid, dup, json.dumps(extra or {})))
    i = db.one("SELECT max(id) FROM jobs")[0]
    db.x("INSERT OR IGNORE INTO dedupe_keys(key, job_id) VALUES(?,?)", (f"ats:{ats}:{slug}:{jid}", dup or i))
    return i


class NoNet:
    """Resolver http that must not be used (the answer is already in the database or the listing)."""
    def get_json(self, *a, **k):
        raise AssertionError("no network expected")

    post_json = get_json


def test_copy_on_greenhouse_takes_the_ashby_job(profile):
    p, db, _ = _pipeline(profile)
    p.resolver.http = NoNet()
    a = _job(db, "Acme Inc", "Software Engineer (NYC)", "ashby", "acme", "aaaa")
    g = _job(db, "Acme", "Software Engineer - New York", "greenhouse", "acme", "123", status="DUPLICATE", dup=a)
    out = p.reroute_walled()
    assert out["moved"] == 1
    r = db.job(a)
    assert (r["ats"], r["ats_company"], r["ats_job_id"]) == ("greenhouse", "acme", "123")
    assert "job-boards.greenhouse.io/embed/job_app?for=acme&token=123" in r["apply_url"]
    assert json.loads(r["extra"])["routes_tried"][0]["ats"] == "ashby"
    assert db.job(g)["status"] == "DUPLICATE"  # one application for the role, never two


def test_listing_link_used_and_captcha_skips_come_back(profile):
    p, db, _ = _pipeline(profile)
    p.resolver.http = NoNet()
    opts = {"apply_options": [{"link": "https://acme.wd5.myworkdayjobs.com/en-US/External/job/NYC/SWE_R123"}]}
    j = _job(db, "Acme", "Software Engineer", "ashby", "acme", "bbbb", status="SKIPPED", extra=opts)
    db.x("UPDATE jobs SET blocker=? WHERE id=?", (p.CAPTCHA_NOTE.format(ats="ashby"), j))
    p.reroute_walled()
    r = db.job(j)
    assert r["status"] == "QUALIFIED" and r["ats"] == "workday" and r["ats_company"] == "acme/wd5/External"


def test_no_other_form_is_not_looked_up_again_today(profile):
    p, db, _ = _pipeline(profile)
    calls = []

    class Http:
        def get_json(self, url, **k):
            calls.append(url)
            return {"jobs": []}

    p.resolver.http = Http()
    j = _job(db, "Lonely", "Software Engineer", "ashby", "lonely", "cccc")
    assert p.reroute_walled() == {"checked": 1, "moved": 0}
    assert db.job(j)["ats"] == "ashby" and calls
    assert p.reroute_walled() == {"checked": 0, "moved": 0}


def test_workday_site_in_registry_found_by_company_name(profile):
    p, db, store = _pipeline(profile)
    store.add_company("workday", "bigco/wd5/Careers", "BigCo")

    class Http:
        def get_json(self, url, **k):
            return {"jobs": []}

        def post_json(self, url, body, **k):
            assert url == "https://bigco.wd5.myworkdayjobs.com/wday/cxs/bigco/Careers/jobs"
            return {"jobPostings": [{"title": "Software Engineer I", "externalPath": "/job/NYC/Software-Engineer-I_R77",
                                     "locationsText": "New York"}]}

    p.resolver.http = Http()
    j = _job(db, "BigCo", "Software Engineer I", "lever", "bigco", "dddd")
    p.reroute_walled()
    r = db.job(j)
    assert (r["ats"], r["ats_job_id"]) == ("workday", "R77")
    assert r["apply_url"] == "https://bigco.wd5.myworkdayjobs.com/Careers/job/NYC/Software-Engineer-I_R77"


def test_captcha_result_moves_job_instead_of_waiting(profile):
    p, db, _ = _pipeline(profile)
    p.resolver.http = NoNet()
    a = _job(db, "Acme", "Software Engineer", "ashby", "acme", "eeee")
    _job(db, "Acme", "Software Engineer", "greenhouse", "acme", "9", status="DUPLICATE", dup=a)
    db.x("UPDATE jobs SET attempts=1 WHERE id=?", (a,))
    status, upd = p.route_attention(db.job(a), JobStatus.BLOCKED, "CAPTCHA challenge after submit")
    assert status == JobStatus.QUALIFIED and upd["not_before"] is None and "greenhouse" in upd["blocker"]
    assert db.job(a)["ats"] == "greenhouse"


def test_old_tries_keep_their_own_site(profile):
    from job_agent.db import iso
    from job_agent.models import utcnow
    p, db, _ = _pipeline(profile)
    p.resolver.http = NoNet()
    a = _job(db, "Acme", "Software Engineer", "ashby", "acme", "ffff")
    _job(db, "Acme", "Software Engineer", "greenhouse", "acme", "10", status="DUPLICATE", dup=a)
    aid = db.start_attempt(a, "live")
    db.x("UPDATE attempts SET finished_at=?, status='BLOCKED', reason='CAPTCHA challenge' WHERE id=?",
         (iso(utcnow()), aid))
    p.reroute_walled()
    from job_agent.reroute import clean_send_rates
    rates = clean_send_rates(db)
    assert rates["ashby"]["captcha"] == 1 and "greenhouse" not in rates


def test_queue_puts_clean_sites_first(profile):
    p, db, _ = _pipeline(profile)
    a = _job(db, "A", "Software Engineer", "ashby", "a", "1")
    g = _job(db, "G", "Software Engineer", "greenhouse", "g", "2")
    w = _job(db, "W", "Software Engineer", "workday", "w/wd1/S", "3")
    assert [r["id"] for r in p.queue(10)] == [g, w, a]


def test_preference_follows_measured_rates():
    from job_agent.reroute import preference, walled
    rates = {"ashby": {"tries": 20, "sent": 18, "captcha": 1, "p": 19 / 22, "captcha_rate": 0.05},
             "greenhouse": {"tries": 20, "sent": 5, "captcha": 10, "p": 6 / 22, "captcha_rate": 0.5}}
    order = preference(rates, {"ashby", "greenhouse", "workday", "lever"})
    assert order.index("ashby") < order.index("greenhouse")
    assert walled(rates) == {"greenhouse", "lever"}  # lever: no data yet, still treated as check-heavy


def test_workday_pause_is_per_employer_site():
    from job_agent.pipeline import submit_host
    assert submit_host({"ats": "workday", "ats_company": "nvidia/wd5/X"}) == "workday:nvidia"
    assert submit_host({"ats": "greenhouse", "ats_company": "acme"}) == "greenhouse"


def test_new_grad_lists_register_workday_sites():
    from job_agent.config import Settings
    from job_agent.sources.base import SourceContext
    from job_agent.sources.boards import NewGradLists

    md = ("| Company | Role | Location | Application | Age |\n|---|---|---|---|---|\n"
          "| BigCo | Software Engineer | New York, NY | [Apply](https://bigco.wd5.myworkdayjobs.com/en-US/Careers/job/"
          "New-York/Software-Engineer_R1) | 0d |\n")

    class Http:
        def get_text(self, url, **k):
            return md

    found = []
    ctx = SourceContext(http=Http(), store=None, settings=Settings(), on_ats_found=lambda a, s, n: found.append((a, s)))
    list(NewGradLists(ctx, {"lists": ["https://raw.githubusercontent.com/x/y/main/README.md"]}).fetch())
    assert ("workday", "bigco/wd5/Careers") in found


def test_guessed_greenhouse_board_must_be_the_same_employer(profile):
    p, db, _ = _pipeline(profile)

    class Http:
        def __init__(self, name):
            self.name = name

        def get_json(self, url, **k):
            if url.endswith("/jobs"):
                return {"jobs": [{"id": 5, "title": "Software Engineer", "location": {"name": "NYC"}}]}
            return {"name": self.name}

    p.resolver.http = Http("Ramp Robotics GmbH")
    j = _job(db, "Ramp", "Software Engineer", "ashby", "ramp", "gggg")
    p.reroute_walled()
    assert db.job(j)["ats"] == "ashby"  # another company's board with the same slug

    p2, db2, _ = _pipeline(profile)
    p2.resolver.http = Http("Ramp")
    k = _job(db2, "Ramp", "Software Engineer", "ashby", "ramp", "hhhh")
    p2.reroute_walled()
    assert db2.job(k)["ats"] == "greenhouse"


def test_workday_scan_skips_postings_read_recently(monkeypatch):
    from job_agent import usage
    from job_agent.sources import ats

    store = {}
    monkeypatch.setattr(usage, "get_value", lambda k, d=None: store.get(k, d))
    monkeypatch.setattr(usage, "set_value", lambda k, v: store.__setitem__(k, v))
    details = []

    class Http:
        def post_json(self, url, body, **k):
            return {"jobPostings": [{"title": "Software Engineer", "externalPath": "/job/NYC/SWE_R1",
                                     "postedOn": "Posted Today"}]}

        def get_json(self, url, **k):
            details.append(url)
            return {"jobPostingInfo": {"jobReqId": "R1", "location": "New York", "jobDescription": "x"}}

    class Store:
        def companies(self):
            return {"workday": [{"slug": "bigco/wd5/Careers", "name": "BigCo"}]}

    class Ctx:
        http = Http()
        store = Store()
        stats = {}
        max_age_days = 30

        @staticmethod
        def title_filter(t):
            return True

    src = ats.Workday(Ctx(), {"queries": ["software engineer"], "max_pages": 1})
    assert len(list(src.fetch())) == 1
    assert len(list(ats.Workday(Ctx(), {"queries": ["software engineer"], "max_pages": 1}).fetch())) == 0
    assert len(details) == 1
