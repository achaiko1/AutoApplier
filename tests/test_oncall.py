"""On-call agent: finds blockages, fixes what it can on the spot, escalates what persists to a guarded code fix,
and takes a shipped fix back when the problem returns."""
import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

# ---------------------------------------------------------------- helpers


def _pipeline(profile, live=False, workers=2):
    from job_agent.config import ConfigStore
    from job_agent.db import DB
    from job_agent.pipeline import Pipeline
    store = ConfigStore()
    store.save_profile(profile)
    s = store.settings()
    s.llm.backend = "none"
    s.match.enabled = False
    s.live_mode = live
    s.rate_limits.parallel_workers = workers
    s.oncall.report_every_minutes = 0  # report tests turn it on and run it inline
    s.oncall.checkpoint_every_minutes = 0  # version-checkpoint tests turn it on
    store.save_settings(s)
    p = Pipeline(store=store, db=DB())
    p.set_state("running")
    return p


def _job(db, co, ats="greenhouse", i=0):
    db.x("INSERT INTO jobs(company, title, description, status, first_seen_at, updated_at, last_seen_at, url, source, "
         "source_job_id, score, seniority, ats) VALUES(?,?,?,'QUALIFIED','2026-12-01','2026-12-01','2026-12-01',"
         "'https://x','t',?,80,'entry',?)", (co, f"Software Engineer {i}", "Entry level", f"{co}{i}", ats))
    return db.one("SELECT max(id) FROM jobs")[0]


class FakeSched:
    def __init__(self, p):
        self.p = p
        self.calls = []

    def loop_alive(self):
        return True

    def restart_loop(self):
        self.calls.append("restart_loop")

    def restart_apply(self):
        self.calls.append("restart_apply")

    def poke(self):
        self.calls.append("poke")


def _fail_cycle(p, n, msg="'int' object has no attribute 'lower'"):
    from job_agent.scheduler import Scheduler
    sch = Scheduler(p)
    for _ in range(n):
        try:
            raise AttributeError(msg)
        except AttributeError as e:
            sch._health("cycle_health", e)


# ---------------------------------------------------------------- guardrails

GOOD = """diff --git a/job_agent/sources/boards.py b/job_agent/sources/boards.py
--- a/job_agent/sources/boards.py
+++ b/job_agent/sources/boards.py
@@ -1,2 +1,2 @@
-    slug = row["slug"].lower()
+    slug = str(row["slug"]).lower()
diff --git a/tests/test_boards.py b/tests/test_boards.py
--- a/tests/test_boards.py
+++ b/tests/test_boards.py
@@ -10,0 +11,3 @@
+def test_numeric_slug():
+    assert norm({"slug": 123}) == "123"
"""


def test_guards_accept_a_small_fix_with_a_test():
    from job_agent.oncall.guards import check
    assert check(GOOD) == []


@pytest.mark.parametrize("patch,why", [
    (GOOD.replace("job_agent/sources/boards.py", "scripts/update-windows.ps1"), "protected"),
    (GOOD.replace("job_agent/sources/boards.py", ".github/workflows/tests.yml"), "protected"),
    (GOOD.replace("job_agent/sources/boards.py", "job_agent/oncall/guards.py"), "protected"),
    (GOOD.replace('str(row["slug"]).lower()', 'str(row["slug"]).lower() if s.live_mode else 0'), "safety rail"),
    (GOOD.replace("+def test_numeric_slug():", "+@pytest.mark.skip\n+def test_numeric_slug():"), "skips"),
    (GOOD.replace("+    assert norm", "-def test_old():\n+    assert norm"), "removes test"),
    (GOOD.replace("+    assert norm", "-    assert old() == 1\n+    assert norm"), "assertion"),
    (GOOD.split("diff --git a/tests")[0], "no regression test"),
    ("diff --git a/tests/test_x.py b/tests/test_x.py\n+def test_a():\n+    assert 1\n", "only tests changed"),
])
def test_guards_block_unsafe_changes(patch, why):
    from job_agent.oncall.guards import check
    bad = check(patch)
    assert bad and any(why in b for b in bad), bad


def test_guards_limit_size():
    from job_agent.oncall.guards import check
    big = GOOD + "".join(f"+    x{i} = {i}\n" for i in range(400))
    assert any("changed lines" in b for b in check(big, max_lines=300))


def test_guards_cli_checks_the_commit(tmp_path):
    """CI runs main's guards.py on the pushed branch: one commit on main, with the on-call trailer."""
    repo = tmp_path / "r"
    _git_repo(repo)
    (repo / "calc.py").write_text("def parse(x):\n    return str(x).lower()\n")
    (repo / "tests" / "test_int.py").write_text("from calc import parse\n\ndef test_int():\n    assert parse(5) == '5'\n")
    _g(repo, "add", "-A")
    _g(repo, "commit", "-qm", "Handle numbers\n\nOn-call-Incident: x1")
    guards = str(Path(__file__).resolve().parents[1] / "job_agent" / "oncall" / "guards.py")
    ok = subprocess.run([sys.executable, guards, "--base", "HEAD~1"], cwd=repo, capture_output=True, text=True)
    assert ok.returncode == 0, ok.stdout
    _g(repo, "commit", "--amend", "-qm", "Handle numbers")  # no trailer: not an on-call commit
    bad = subprocess.run([sys.executable, guards, "--base", "HEAD~1"], cwd=repo, capture_output=True, text=True)
    assert bad.returncode == 1 and "On-call-Incident" in bad.stdout


# ---------------------------------------------------------------- detection

def test_one_failing_phase_no_longer_stops_the_scan(profile, monkeypatch):
    """The 12-13 incident: re-checking queued jobs raised on every cycle, so no board was scanned for hours."""
    p = _pipeline(profile)
    calls = []
    first = {"n": 0}

    def qualify(*a, **k):
        first["n"] += 1
        if first["n"] == 1:
            raise AttributeError("'int' object has no attribute 'lower'")
        return {}
    monkeypatch.setattr(p, "qualify", qualify)
    monkeypatch.setattr(p, "discover", lambda *a, **k: calls.append("discover") or {})
    monkeypatch.setattr(p, "match_jobs", lambda *a, **k: {})
    monkeypatch.setattr(p, "sync", lambda *a, **k: {})
    monkeypatch.setattr(p, "confirm_by_email", lambda: 0)
    out = p.cycle(apply=False)
    assert calls == ["discover"]
    assert out["phase_errors"][0]["phase"] == "re-checking queued jobs"
    assert "lower" in out["phase_errors"][0]["traceback"]


def test_repeated_cycle_errors_are_a_blockage(profile):
    from job_agent.models import utcnow
    from job_agent.oncall import detect
    p = _pipeline(profile)
    _fail_cycle(p, 1)
    assert detect.cycle_failures(p, utcnow()) is None
    _fail_cycle(p, 1)
    f = detect.cycle_failures(p, utcnow())
    assert f and f.escalate and "lower" in f.detail["traceback"] and f.detail["failures"] == 2
    from job_agent.scheduler import Scheduler
    Scheduler(p)._health("cycle_health", None)  # a clean cycle clears it
    assert detect.cycle_failures(p, utcnow()) is None


def test_idle_browsers_with_ready_jobs(profile):
    from job_agent.db import iso
    from job_agent.models import utcnow
    from job_agent.oncall import detect
    p = _pipeline(profile)
    now = utcnow()
    assert detect.idle_browsers(p, now, 15, now - timedelta(hours=1)) is None  # nothing ready: not a blockage
    jid = _job(p.db, "Acme")
    f = detect.idle_browsers(p, now, 15, now - timedelta(hours=1))
    assert f and f.kind == "idle_browsers" and "Acme" in f.detail["ready_sample"][0]
    assert detect.idle_browsers(p, now, 15, now - timedelta(minutes=5)) is None  # just started
    p.db.x("INSERT INTO attempts(job_id, mode, started_at, status) VALUES(?,?,?,?)",
           (jid, "dry", iso(now - timedelta(minutes=3)), "IN_PROGRESS"))
    assert detect.idle_browsers(p, now, 15, now - timedelta(hours=1)) is None  # a browser is working
    p.set_state("paused")
    assert detect.idle_browsers(p, now + timedelta(hours=2), 15) is None  # paused on purpose


def test_stale_scan(profile):
    from job_agent.db import iso
    from job_agent.models import utcnow
    from job_agent.oncall import detect
    p = _pipeline(profile)
    now = utcnow()
    p.db.set_state("last_cycle", {"at": iso(now - timedelta(minutes=40))})
    assert detect.scan_stale(p, now) is None
    p.db.set_state("last_cycle", {"at": iso(now - timedelta(hours=10))})
    f = detect.scan_stale(p, now)
    assert f and f.escalate  # stale with no failing cycle = hung somewhere: worth a look
    _fail_cycle(p, 2)
    assert not detect.scan_stale(p, now).escalate  # the failing cycle is escalated on its own


def test_all_work_behind_a_resting_site(profile, monkeypatch):
    from job_agent.db import iso
    from job_agent.models import utcnow
    from job_agent.oncall import detect
    p = _pipeline(profile, live=True)
    now = utcnow()
    jid = _job(p.db, "Acme", "lever")
    for i in range(6):
        p.db.x("INSERT INTO attempts(job_id, mode, started_at, finished_at, status, reason) VALUES(?,?,?,?,?,?)",
               (jid, "live", iso(now - timedelta(minutes=10 + i)), iso(now - timedelta(minutes=9 + i)), "FAILED",
                "TypeError: 'NoneType' object is not subscriptable"))
    monkeypatch.setattr(p, "walled_ats", lambda *a, **k: set())
    monkeypatch.setattr(p, "bot_check_burst_ats", lambda *a, **k: {"lever"})
    f = detect.resting_pileup(p, now)
    assert f and f.escalate and "lever" in f.summary and f.detail["sites"]["lever"]["failed"] == 6
    for i in range(3):
        _job(p.db, f"Beta{i}", "greenhouse", i)
    assert detect.resting_pileup(p, now) is None  # other sites still have plenty of work


def test_most_work_behind_a_resting_site(profile, monkeypatch):
    """12-13 evening: 287 of 290 ready jobs were on Ashby while it rested after CAPTCHAs; browsers idle."""
    from job_agent.models import utcnow
    from job_agent.oncall import detect
    p = _pipeline(profile, live=True)
    for i in range(29):
        _job(p.db, f"Co{i}", "ashby", i)
    _job(p.db, "Other", "greenhouse", 99)
    monkeypatch.setattr(p, "walled_ats", lambda *a, **k: {"ashby"})
    monkeypatch.setattr(p, "bot_check_burst_ats", lambda *a, **k: set())
    f = detect.resting_pileup(p, utcnow())
    assert f and "29 of 30" in f.summary and not f.escalate  # CAPTCHAs, not our bug: report, don't patch code


def test_error_burst(profile):
    from job_agent.models import utcnow
    from job_agent.oncall import detect
    p = _pipeline(profile)
    for i in range(6):
        p.db.log("apply", f"form fill crashed on job {i}: KeyError 'name'", "error")
    fs = detect.error_bursts(p, utcnow())
    assert len(fs) == 1 and fs[0].detail["count"] == 6


# ---------------------------------------------------------------- on-call loop

def test_persisting_blockage_heals_then_escalates_once(profile):
    from job_agent.oncall import fixer
    from job_agent.oncall.agent import OnCall
    p = _pipeline(profile)
    _fail_cycle(p, 3)
    spawned = []
    oc = OnCall(FakeSched(p), spawn=spawned.append)
    rep = oc.check()
    assert "poke" in oc.sched.calls and not spawned  # first: fix on the spot (rescan)
    assert rep["findings"][0]["kind"] == "cycle_failures"
    oc.check()
    assert len(spawned) == 1 and spawned[0][0] == "fix"
    inc = json.loads(Path(spawned[0][1]).read_text(encoding="utf-8"))
    assert inc["kind"] == "cycle_failures" and "lower" in inc["tracebacks"][0]
    assert "Test Candidate" not in json.dumps(inc)
    oc.check()
    assert len(spawned) == 1  # not again while it is being handled
    assert any("Claude Code is investigating" in r["message"] for r in p.db.q("SELECT message FROM events WHERE kind='oncall'"))
    assert fixer.active() == {}


def test_escalation_respects_limits(profile):
    from job_agent.oncall import fixer
    from job_agent.oncall.agent import OnCall
    p = _pipeline(profile)
    _fail_cycle(p, 3)
    for i in range(8):  # the daily limit (oncall.max_fixes_per_day)
        fixer.record({"action": "fix", "key": f"other{i}", "outcome": "diagnosed_only"})
    spawned = []
    oc = OnCall(FakeSched(p), spawn=spawned.append)
    oc.check(); oc.check()
    assert not spawned
    assert "limit" in (p.db.get_state("oncall_notice") or {}).get("message", "")


def test_problem_whose_fix_was_reverted_goes_to_the_person(profile):
    from job_agent.oncall import fixer
    from job_agent.oncall.agent import OnCall
    p = _pipeline(profile)
    _fail_cycle(p, 3)
    key = "cycle_failures:" + __import__("job_agent.oncall.errors", fromlist=["x"]).signature(
        "AttributeError: 'int' object has no attribute 'lower'")
    fixer.record({"action": "revert", "key": key, "outcome": "reverted"})
    spawned = []
    oc = OnCall(FakeSched(p), spawn=spawned.append)
    oc.check(); oc.check()
    assert not spawned and "needs you" in p.db.get_state("oncall_notice")["message"]


def test_auto_fix_off_only_reports(profile):
    from job_agent.oncall.agent import OnCall
    p = _pipeline(profile)
    s = p.store.settings(); s.oncall.auto_fix = False; p.store.save_settings(s)
    _fail_cycle(p, 3)
    spawned = []
    oc = OnCall(FakeSched(p), spawn=spawned.append)
    oc.check(); oc.check()
    assert not spawned and "needs you" in p.db.get_state("oncall_notice")["message"]


def test_shipped_fix_is_reverted_when_the_problem_returns(profile, monkeypatch):
    from job_agent.oncall import errors, fixer
    from job_agent.oncall.agent import OnCall
    p = _pipeline(profile)
    monkeypatch.setattr(fixer, "git_head", lambda root=None: "fixsha")
    monkeypatch.setattr(fixer, "contains", lambda a, b, root=None: True)
    key = "cycle_failures:" + errors.signature("AttributeError: 'int' object has no attribute 'lower'")
    fixer.set_active({"id": "i1", "key": key, "kind": "cycle_failures", "fix_sha": "fixsha", "status": "shipped",
                      "shipped_at": "2026-12-13T00:00:00+00:00"})
    spawned = []
    oc = OnCall(FakeSched(p), spawn=spawned.append)
    from job_agent.models import utcnow
    t0 = utcnow()
    assert "probation" in oc.check(t0)["probation"]
    assert fixer.active()["status"] == "deployed"
    _fail_cycle(p, 2)
    oc.check(t0 + timedelta(minutes=10))
    oc.check(t0 + timedelta(minutes=20))
    assert spawned and spawned[-1][0] == "revert"
    assert fixer.active()["status"] == "reverting"


def test_fix_holds_after_probation(profile, monkeypatch):
    from job_agent.models import utcnow
    from job_agent.oncall import fixer
    from job_agent.oncall.agent import OnCall
    p = _pipeline(profile)
    monkeypatch.setattr(fixer, "git_head", lambda root=None: "fixsha")
    monkeypatch.setattr(fixer, "contains", lambda a, b, root=None: True)
    fixer.set_active({"id": "i1", "key": "k", "fix_sha": "fixsha", "status": "shipped"})
    oc = OnCall(FakeSched(p), spawn=lambda a: None)
    t0 = utcnow()
    oc.check(t0)
    assert oc.check(t0 + timedelta(minutes=61))["probation"] == "held"
    assert fixer.active()["status"] == "resolved"


def test_rolled_back_update_reverts_the_fix(profile, monkeypatch, data_dir):
    from job_agent.oncall import fixer
    from job_agent.oncall.agent import OnCall
    p = _pipeline(profile)
    monkeypatch.setattr(fixer, "git_head", lambda root=None: "oldsha")
    monkeypatch.setattr(fixer, "contains", lambda a, b, root=None: a == "fixsha" and b == "fixsha")
    fixer.set_active({"id": "i1", "key": "k", "fix_sha": "fixsha", "status": "shipped"})
    (data_dir / "update.bad").write_text("fixsha\n")
    spawned = []
    OnCall(FakeSched(p), spawn=spawned.append).check()
    assert spawned and spawned[0][0] == "revert"


# ---------------------------------------------------------------- the fixer, end to end on a scratch repo

def _g(cwd, *args):
    cp = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert cp.returncode == 0, cp.stderr
    return cp.stdout.strip()


def _git_repo(repo: Path):
    repo.mkdir(parents=True)
    _g(repo, "init", "-q", "-b", "main")
    _g(repo, "config", "user.email", "t@example.com")
    _g(repo, "config", "user.name", "T")
    (repo / "calc.py").write_text("def parse(x):\n    return x.lower()\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "import sys, os\nsys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))\n"
        "from calc import parse\n\n\ndef test_parse():\n    assert parse('A') == 'a'\n")
    (repo / "conftest.py").write_text("")
    _g(repo, "add", "-A")
    _g(repo, "commit", "-qm", "init")


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    try:  # (shutil.which is stubbed by conftest so tests never find the real claude CLI)
        subprocess.run(["git", "--version"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("git not installed")
    src = tmp_path / "src"
    _git_repo(src)
    origin = tmp_path / "origin.git"
    _g(tmp_path, "clone", "-q", "--bare", str(src), str(origin))
    local = tmp_path / "local"
    _g(tmp_path, "clone", "-q", str(origin), str(local))
    _g(local, "config", "user.email", "t@example.com")
    _g(local, "config", "user.name", "T")
    import job_agent.oncall.fixer as fx
    monkeypatch.setattr(fx, "REPO_ROOT", local)
    return {"origin": origin, "local": local}


def _incident(data_dir):
    path = data_dir / "inc.json"
    path.write_text(json.dumps({"id": "20261213-1-cycle-failures", "key": "cycle_failures:x", "kind": "cycle_failures",
                                "summary": "the scan cycle failed 3 times", "diagnose": "-"}))
    return path


def _verdict(**k):
    return {"can_fix": True, "root_cause": "a board slug read as a number", "diagnosis": "d",
            "fix_summary": "read slugs as text", "commit_title": "Read board slugs as text", "risk": "low",
            "needs_person": "", **k}


def test_fixer_ships_a_checked_fix(scratch, data_dir):
    from job_agent.oncall import fixer

    def ask(inc, wt, model, minutes):
        (wt / "calc.py").write_text("def parse(x):\n    return str(x).lower()\n")
        (wt / "tests" / "test_calc_int.py").write_text(
            "import sys, os\nsys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))\n"
            "from calc import parse\n\n\ndef test_number():\n    assert parse(5) == '5'\n")
        return _verdict()

    def ci(sha, minutes):  # what the oncall-ship workflow does after its checks pass
        _g(scratch["local"], "push", "-q", "origin", f"{sha}:refs/heads/main")
        return True
    updates = []
    res = fixer.run_fix(_incident(data_dir), ask=ask, wait=ci, update=lambda: updates.append(1) or True)
    assert res["outcome"] == "shipped", res
    assert _g(scratch["origin"], "rev-parse", "main") == res["sha"]
    msg = _g(scratch["origin"], "log", "-1", "--format=%B", "main")
    assert "On-call-Incident: 20261213-1-cycle-failures" in msg and "board slug" in msg
    assert updates == [1]
    assert fixer.active()["status"] == "shipped" and fixer.active()["fix_sha"] == res["sha"]
    assert fixer.history()[-1]["outcome"] == "shipped"
    assert not (data_dir / "oncall" / "wt" / "20261213-1-cycle-failures").exists()  # working copy cleaned up
    assert _g(scratch["local"], "status", "--porcelain") == ""  # the running agent's folder untouched


def test_fixer_does_not_ship_a_fix_that_fails_a_guardrail(scratch, data_dir):
    from job_agent.oncall import fixer

    def ask(inc, wt, model, minutes):  # "fixes" it by changing what the test expects
        (wt / "calc.py").write_text("def parse(x):\n    return str(x)\n")
        t = (wt / "tests" / "test_calc.py")
        t.write_text(t.read_text().replace("assert parse('A') == 'a'", "assert parse('A') == 'A'"))
        return _verdict()
    res = fixer.run_fix(_incident(data_dir), ask=ask, wait=lambda *a: pytest.fail("must not ship"),
                        update=lambda: pytest.fail("must not install"))
    assert res["outcome"] == "needs_review" and res["branch"].startswith("oncall-review/")
    assert any("assertion" in r for r in res["reasons"])
    main = _g(scratch["origin"], "rev-parse", "main")
    assert main == _g(scratch["local"], "rev-parse", "HEAD")  # main unchanged
    assert fixer.active() == {}


def test_fixer_needs_a_test_that_fails_on_the_old_code(scratch, data_dir):
    from job_agent.oncall import fixer

    def ask(inc, wt, model, minutes):
        (wt / "calc.py").write_text("def parse(x):\n    return str(x).lower()\n")
        (wt / "tests" / "test_more.py").write_text(  # passes before and after: proves nothing
            "import sys, os\nsys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))\n"
            "from calc import parse\n\n\ndef test_more():\n    assert parse('B') == 'b'\n")
        return _verdict()
    res = fixer.run_fix(_incident(data_dir), ask=ask, wait=lambda *a: pytest.fail("must not ship"),
                        update=lambda: None)
    assert res["outcome"] == "needs_review" and any("passes on the old code" in r for r in res["reasons"])


def test_fixer_reports_a_cause_outside_the_code(scratch, data_dir):
    from job_agent.oncall import fixer
    res = fixer.run_fix(_incident(data_dir), ask=lambda *a: _verdict(can_fix=False, diagnosis="Lever is down"),
                        wait=lambda *a: pytest.fail("x"), update=lambda: None)
    assert res["outcome"] == "diagnosed_only"
    from job_agent.db import DB
    assert "Lever is down" in DB().get_state("oncall_notice")["message"]


def test_fixer_installs_a_newer_version_first(scratch, data_dir, tmp_path):
    from job_agent.oncall import fixer
    other = tmp_path / "other"
    _g(tmp_path, "clone", "-q", str(scratch["origin"]), str(other))
    _g(other, "config", "user.email", "t@example.com"); _g(other, "config", "user.name", "T")
    (other / "calc.py").write_text("def parse(x):\n    return str(x).lower()\n")
    _g(other, "commit", "-qam", "fixed by a person"); _g(other, "push", "-q", "origin", "main")
    updates = []
    res = fixer.run_fix(_incident(data_dir), ask=lambda *a: pytest.fail("no need to ask"),
                        wait=lambda *a: True, update=lambda: updates.append(1))
    assert res["outcome"] == "newer_version" and updates == [1]


def test_revert_goes_through_the_same_path(scratch, data_dir):
    from job_agent.oncall import fixer
    local = scratch["local"]
    (local / "calc.py").write_text("def parse(x):\n    return str(x).lower()\n")
    _g(local, "commit", "-qam", "fix\n\nOn-call-Incident: i1")
    _g(local, "push", "-q", "origin", "main")
    sha = _g(local, "rev-parse", "HEAD")
    fixer.set_active({"id": "i1", "key": "k", "fix_sha": sha, "status": "reverting"})
    pushed = []

    def ci(s, minutes):
        pushed.append(s)
        _g(local, "push", "-q", "origin", f"{s}:refs/heads/main")
        return True
    res = fixer.run_revert("the same problem came back", wait=ci, update=lambda: None)
    assert res["outcome"] == "reverted", res
    msg = _g(scratch["origin"], "log", "-1", "--format=%B", "main")
    assert msg.startswith("Revert ") and "On-call-Incident: i1-revert" in msg
    assert fixer.active()["status"] == "reverted" and fixer.needs_human("k")
    guards = str(Path(__file__).resolve().parents[1] / "job_agent" / "oncall" / "guards.py")
    _g(local, "fetch", "-q", "origin"); _g(local, "checkout", "-q", "--detach", "origin/main")
    check = subprocess.run([sys.executable, guards, "--base", "HEAD~1"], cwd=local, capture_output=True, text=True)
    assert check.returncode == 0, check.stdout


# ---------------------------------------------------------------- the periodic report

def _report_pipeline(profile, monkeypatch, live=True):
    p = _pipeline(profile, live=live)
    s = p.store.settings(); s.oncall.report_every_minutes = 120; s.llm.backend = "claude_code"; p.store.save_settings(s)
    import job_agent.profile.llm as llm_mod
    monkeypatch.setattr(llm_mod.LLM, "waiting", lambda self: None)
    return p


def test_report_flags_work_stuck_behind_a_resting_site_and_notifies(profile, monkeypatch):
    from job_agent.oncall.agent import OnCall
    p = _report_pipeline(profile, monkeypatch)
    for i in range(29):
        _job(p.db, f"Co{i}", "ashby", i)
    _job(p.db, "Other", "greenhouse", 99)
    monkeypatch.setattr(p, "walled_ats", lambda *a, **k: {"ashby"})
    monkeypatch.setattr(p, "bot_check_burst_ats", lambda *a, **k: set())
    sent = []
    oc = OnCall(FakeSched(p), spawn=lambda a: None)
    oc.sync_reports = True
    oc.report_hooks = {"triage": lambda snap, text, model: None, "text_fn": lambda: "== Agent ==\n  fake diagnose",
                       "deliver_fn": lambda rep, prev, url, always: sent.append(rep) or ["windows"]}
    oc.check()
    rep = p.db.get_state("oncall_report")
    assert rep["status"] == "blocked" and "ashby" in rep["headline"]
    assert rep["snapshot"]["ready_behind_resting"] == 29 and sent
    assert "fake diagnose" in Path(rep["file"]).read_text(encoding="utf-8")
    oc.check()  # not due again for 2 hours
    assert len(p.db.get_state("oncall_reports")) == 1


def test_report_notifies_only_on_change():
    from job_agent.oncall.report import deliver
    shown = []
    t = lambda title, body: shown.append(title) or True
    ok = {"status": "healthy", "headline": "fine", "issues": []}
    bad = {"status": "blocked", "headline": "stuck", "issues": [{"key": "a", "issue": "x"}]}
    assert deliver(ok, {"status": "healthy"}, "", False, toast_fn=t) == []
    assert deliver(bad, ok, "", False, toast_fn=t) == ["windows"]
    assert deliver(bad, bad, "", False, toast_fn=t) == []  # same problem: no repeat
    assert deliver(ok, bad, "", False, toast_fn=t) == ["windows"] and shown[-1].endswith("back to normal")
    pushed = []
    deliver(bad, ok, "https://ntfy.example/t", False, toast_fn=t, push_fn=lambda *a: pushed.append(a) or True)
    assert pushed and pushed[0][3] == "high"


def test_every_issue_in_a_report_starts_a_fix(profile, monkeypatch):
    # D, 2026-12-17: every issue the on-call report names is acted on at once, not after a second report
    from job_agent.oncall.agent import OnCall
    p = _report_pipeline(profile, monkeypatch, live=False)
    issue = {"key": "workday-upload-crash", "issue": "every Workday application fails at the resume upload",
             "evidence": "FAILED | Workday | TypeError", "likely_code_bug": True}
    triage = lambda snap, text, model: {"status": "slowed", "headline": "Workday applications all fail",
                                        "issues": [issue]}
    spawned = []
    oc = OnCall(FakeSched(p), spawn=spawned.append)
    oc.sync_reports = True
    oc.report_hooks = {"triage": triage, "text_fn": lambda: "diag", "deliver_fn": lambda *a: []}
    oc.check()
    assert p.db.get_state("oncall_report")["status"] == "slowed"
    assert spawned and spawned[0][0] == "fix"
    inc = json.loads(Path(spawned[0][1]).read_text(encoding="utf-8"))
    assert inc["kind"] == "report_issue" and inc["diagnose"].startswith("SLOWED")


# ---------------------------------------------------------------- version checkpoints

def _tries(db, jid, start, n, sent=0, captcha=0, failed=0):
    from job_agent.db import iso
    k = 0
    for status, reason, count in (("SUBMITTED_CONFIRMED", "", sent), ("BLOCKED", "CAPTCHA shown", captcha),
                                  ("FAILED", "TypeError", failed), ("NEEDS_REVIEW", "question", n - sent - captcha - failed)):
        for _ in range(count):
            t = start + timedelta(minutes=2 * k)
            k += 1
            db.x("INSERT INTO attempts(job_id, mode, started_at, finished_at, status, reason) VALUES(?,?,?,?,?,?)",
                 (jid, "live", iso(t), iso(t + timedelta(minutes=1)), status, reason))


def _versions(p, now, good=(60, 30, 0, 2), bad=(60, 8, 0, 2)):
    from job_agent.oncall import checkpoints
    jid = _job(p.db, "Acme")
    checkpoints.record_start(p.db, "a" * 40, "good version", now - timedelta(hours=10))
    _tries(p.db, jid, now - timedelta(hours=10), *good)
    checkpoints.record_start(p.db, "b" * 40, "new version", now - timedelta(hours=5))
    _tries(p.db, jid, now - timedelta(hours=5), *bad)


def test_version_numbers_and_regression(profile):
    from job_agent.models import utcnow
    from job_agent.oncall import checkpoints
    p = _pipeline(profile, live=True)
    now = utcnow()
    _versions(p, now)
    vs = checkpoints.by_version(p.db, now)
    assert [v["sha"][0] for v in vs] == ["a", "b"]
    assert vs[0]["success_rate"] == 0.5 and vs[1]["success_rate"] == round(8 / 60, 3) and vs[0]["hours"] == 5
    reg = checkpoints.regression(p.db, "b" * 40, p.settings.oncall, now)
    assert reg and reg["good"] == "a" * 40 and "success rate" in reg["reasons"][0]
    assert checkpoints.regression(p.db, "b" * 40, p.settings.oncall, now, bad=("a" * 40,)) is None
    cp = checkpoints.checkpoint(p.db, "b" * 40, now)
    assert len(cp["versions"]) == 2 and "b" * 8 in checkpoints.format_table(vs, "b" * 40)


def test_captchas_alone_never_trigger_a_rollback(profile):
    """More CAPTCHAs on the new version (sites, not code) with the same success on the rest: no rollback."""
    from job_agent.models import utcnow
    from job_agent.oncall import checkpoints
    p = _pipeline(profile, live=True)
    now = utcnow()
    _versions(p, now, good=(60, 30, 0, 0), bad=(60, 15, 30, 0))  # half the tries hit CAPTCHAs, 15 of 30 sent
    assert checkpoints.regression(p.db, "b" * 40, p.settings.oncall, now) is None


def test_more_errors_trigger_a_rollback_small_samples_do_not(profile):
    from job_agent.oncall import checkpoints
    base = {"success_rate": 0.5, "eligible": 60, "sent": 30, "error_rate": 0.05, "tries": 60, "errors": 3}
    worse = {"success_rate": 0.45, "eligible": 60, "sent": 27, "error_rate": 0.3, "tries": 60, "errors": 18}
    assert any("errors" in r for r in checkpoints.compare(worse, base))
    small = {"success_rate": 0.2, "eligible": 5, "sent": 1, "error_rate": 0.2, "tries": 5, "errors": 1}
    assert checkpoints.compare(small, base) == []  # too few tries to be sure


def test_on_call_rolls_back_a_worse_version_once(profile, monkeypatch):
    from job_agent.models import utcnow
    from job_agent.oncall import fixer
    from job_agent.oncall.agent import OnCall
    p = _pipeline(profile, live=True)
    s = p.store.settings(); s.oncall.checkpoint_every_minutes = 180; p.store.save_settings(s)
    now = utcnow()
    _versions(p, now)
    spawned = []
    oc = OnCall(FakeSched(p), spawn=spawned.append)
    monkeypatch.setattr(oc, "head", lambda: "b" * 40)
    assert oc.check(now)["checkpoint"].startswith("rolling back")
    assert spawned[0][0] == "rollback"
    reg = json.loads(Path(spawned[0][1]).read_text(encoding="utf-8"))
    assert reg["good"] == "a" * 40 and reg["bad"] == "b" * 40
    fixer.record({"action": "rollback", "key": "rollback:" + "b" * 40, "bad": "b" * 40, "outcome": "error"})
    assert oc.check(now + timedelta(hours=4))["checkpoint"] == "rollback already tried for this version"
    assert [a for a in spawned if a[0] == "rollback"] == [spawned[0]]  # (the no-send check may start a fix)


def test_rollback_restores_the_better_version_with_a_write_up(scratch, data_dir):
    from job_agent.oncall import fixer
    local = scratch["local"]
    (local / "job_agent" / "oncall").mkdir(parents=True)
    for f in ("checkpoints.py", "guards.py"):
        (local / "job_agent" / "oncall" / f).write_text("# stand-in\n")
    _g(local, "add", "-A"); _g(local, "commit", "-qm", "on-call exists")
    good = _g(local, "rev-parse", "HEAD")
    (local / "calc.py").write_text("def parse(x):\n    return x.lower().strip()\n")
    (local / "extra.py").write_text("X = 1\n")
    _g(local, "add", "-A"); _g(local, "commit", "-qm", "faster parsing")
    bad = _g(local, "rev-parse", "HEAD")
    _g(local, "push", "-q", "origin", "main")
    reg = {"id": "20261214-1-rollback", "good": good, "bad": bad, "reasons": ["success rate 13% vs 50%"],
           "base": {"sha": good, "hours": 5, "tries": 60, "sent": 30, "success_rate": 0.5, "sent_per_hour": 6,
                    "error_rate": 0.03, "captcha_rate": 0.03},
           "new": {"sha": bad, "hours": 5, "tries": 60, "sent": 8, "success_rate": 0.13, "sent_per_hour": 1.6,
                   "error_rate": 0.03, "captcha_rate": 0.03}}
    path = data_dir / "reg.json"
    path.write_text(json.dumps(reg))

    def ci(sha, minutes):
        _g(local, "push", "-q", "origin", f"{sha}:refs/heads/main")
        return True
    pm = lambda reg, cwd, model: {"title": "Parsing change broke form answers", "suspect_commits": [bad],
                                   "cause": "strip() dropped required text", "lesson": "test parsing with real answers",
                                   "confidence": "medium"}
    res = fixer.run_rollback(path, wait=ci, update=lambda: None, postmortem=pm)
    assert res["outcome"] == "rolled_back", res
    _g(local, "fetch", "-q", "origin"); _g(local, "checkout", "-q", "--detach", "origin/main")
    assert (local / "calc.py").read_text() == "def parse(x):\n    return x.lower()\n" and not (local / "extra.py").exists()
    doc = (local / "docs" / "regressions" / "20261214-1-rollback.md").read_text()
    assert "Parsing change broke" in doc and "**Lesson:** test parsing" in doc and "13%" in doc
    assert "strip() dropped" in fixer.past_lessons(local) or "test parsing" in fixer.past_lessons(local)
    guards = str(Path(__file__).resolve().parents[1] / "job_agent" / "oncall" / "guards.py")
    check = subprocess.run([sys.executable, guards, "--base", "HEAD~1"], cwd=local, capture_output=True, text=True)
    assert check.returncode == 0, check.stdout
    assert "rolled back" in __import__("job_agent.db", fromlist=["DB"]).DB().get_state("oncall_notice")["message"]


def test_send_gap_reports_why(profile, tmp_path, monkeypatch):
    from datetime import timedelta
    from job_agent.config import ConfigStore
    from job_agent.db import DB, iso
    from job_agent.models import utcnow
    from job_agent.oncall import detect
    from job_agent.pipeline import Pipeline
    store = ConfigStore()
    store.save_profile(profile)
    s = store.settings()
    s.live_mode = True
    store.save_settings(s)
    db = DB()
    p = Pipeline(store=store, db=db)
    monkeypatch.setattr(p, "state", lambda: "running")
    monkeypatch.setattr(p, "killed", lambda: False)
    old = iso(utcnow() - timedelta(hours=3))
    db.x("INSERT INTO events(ts, level, kind, message) VALUES(?,?,?,?)", (old, "info", "control", "state -> running"))
    f = detect.send_gap(p, utcnow())
    assert f and f.kind == "send_gap" and "nothing sent" in f.summary
    assert f.key == "send_gap" and not f.escalate and "explained by the data" in f.summary  # empty queue
    # a try that ended at a question in the last hour: not explained, so Claude Code is called in at once
    db.x("INSERT INTO jobs(source, source_job_id, company, title, url, status, first_seen_at, last_seen_at, updated_at) VALUES('t','1','Co','SWE','u',"
         "'NEEDS_REVIEW',?,?,?)", (iso(utcnow()),) * 3)
    jid = db.one("SELECT max(id) FROM jobs")[0]
    db.x("INSERT INTO attempts(job_id, mode, started_at, status, reason) VALUES(?,?,?,?,?)",
         (jid, "live", iso(utcnow() - timedelta(minutes=10)), "NEEDS_REVIEW", "1 unresolved required question(s)"))
    f = detect.send_gap(p, utcnow())
    assert f.key == "send_gap:unexplained" and f.escalate and f.persist_checks == 1
    assert "1 found" in f.summary


def test_fix_limit_counts_only_the_last_day(profile):
    from datetime import timedelta
    from job_agent.db import iso
    from job_agent.models import utcnow
    from job_agent.oncall import fixer
    _pipeline(profile)
    old = iso(utcnow() - timedelta(days=3))
    h = [{"at": old, "action": "fix", "key": "send_gap"}] * 5 + [{"at": iso(utcnow()), "action": "fix", "key": "send_gap"}]
    assert fixer.tries_for("send_gap", h) == 1


def test_several_report_issues_start_one_fix_with_its_own_id(profile):
    from job_agent.models import utcnow
    from job_agent.oncall import detect
    from job_agent.oncall.agent import OnCall
    p = _pipeline(profile)
    spawned = []
    oc = OnCall(FakeSched(p), spawn=spawned.append)
    now = utcnow()
    outs = []
    for k in ("workday-block", "needs-you-questions", "idle-browsers"):
        f = detect.Finding("report_issue", f"report:{k}", f"issue {k}", escalate=True)
        oc.seen[f.key] = {"first": now.isoformat(), "checks": 3}
        outs.append(oc.escalate(f, now))
    assert outs[0] == "investigating" and outs[1:] == ["another fix is running"] * 2
    assert len(spawned) == 1 and "workday-block" in Path(spawned[0][1]).name
    assert "escalated_at" not in oc.seen["report:needs-you-questions"]  # tried again on a later check


def test_fix_that_cannot_get_the_lock_leaves_the_running_fix_alone(profile, tmp_path, monkeypatch):
    from job_agent.oncall import fixer
    _pipeline(profile)
    inc = tmp_path / "inc.json"
    inc.write_text(json.dumps({"id": "20261221-000000-x", "key": "k", "summary": "s"}), encoding="utf-8")
    dropped = []
    monkeypatch.setattr(fixer, "_drop_worktree", dropped.append)
    with fixer.Lock():
        res = fixer.run_fix(inc, ask=None, wait=None, update=None)
    assert res["outcome"] == "skipped" and not dropped
    assert fixer.tries_for("k") == 0  # a collision is not a try
    assert not fixer.Lock().held()


def test_same_report_theme_is_not_investigated_twice_a_day(profile):
    from datetime import timedelta
    from job_agent.db import iso
    from job_agent.models import utcnow
    from job_agent.oncall import detect, fixer
    from job_agent.oncall.agent import OnCall, theme
    assert theme("report:workday-resting-bot-block") == "workday"
    assert theme("report:lever-zero-sent", "Every recent Lever try hit a CAPTCHA.") == "captcha"
    assert theme("report:no-new-jobs-from-scans") == "discovery"
    p = _pipeline(profile)
    now = utcnow()
    fixer.record({"action": "fix", "kind": "report_issue", "key": "report:captcha-wall-queue",
                  "outcome": "diagnosed_only", "summary": "ready jobs held behind CAPTCHA companies"})
    spawned = []
    oc = OnCall(FakeSched(p), spawn=spawned.append)

    def esc(key, summary):
        f = detect.Finding("report_issue", key, summary, escalate=True, persist_checks=1)
        oc.seen[f.key] = {"first": iso(now), "checks": 1}
        return oc.escalate(f, now)
    assert esc("report:captcha-companies-hold-whole-queue", "The whole queue waits on CAPTCHA sites").startswith(
        "already investigated")
    assert not spawned
    assert esc("report:needs-you-unanswerable-questions", "Questions the agent can't answer") == "investigating"
    assert len(spawned) == 1  # questions can have a fix: never skipped as a repeat
    oc._spawned_at = -1e9
    h = fixer.history()
    h[0]["at"] = iso(now - timedelta(hours=25))  # a day later the theme gets a fresh look
    fixer._write(fixer.oncall_dir() / "history.json", h)
    fixer.Lock().path.unlink(missing_ok=True)
    assert esc("report:captcha-wall-most-queue", "Most ready jobs wait on CAPTCHA companies") == "investigating"
