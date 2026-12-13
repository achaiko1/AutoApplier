"""On-call agent: keeps the agent applying without anyone watching.

Three layers, each only acting when the one before it could not clear the problem:

1. detect (``detect.py``) - every few minutes, look for active blockages: scan cycles failing again and
   again, browsers idle while jobs are ready, scans going stale, all ready work stuck behind resting sites,
   the same error repeating. Runs whether or not applications were sent recently.
2. heal (``agent.py``) - the fixes that need no code change: restart the browsers, start a scan, release
   held jobs, clear leftover update pauses. Every finding and action is logged.
3. escalate (``fixer.py``) - a blockage that is still there on later checks goes to Claude Code in a
   separate copy of the code (git worktree). It diagnoses the cause and writes a fix with a regression
   test. The fix ships only through the guardrails in ``guards.py`` (small diff, no safety-rail or
   protected-file changes, no skipped or deleted tests, a new test that fails on the old code, the whole
   suite passing), then CI (``.github/workflows/oncall-ship.yml``) runs the tests again on Windows and Linux
   and fast-forwards main, and the self-update installs it. A shipped fix is on probation: if the same
   blockage comes back, or the update was rolled back, the fix is reverted the same way.
"""
