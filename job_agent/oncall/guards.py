"""Guardrails for code changes the on-call agent ships without a person reviewing them.

Standalone (standard library only) on purpose: CI runs the copy of this file from main, not the one on the
branch being checked, so a fix cannot loosen its own checks.

    python job_agent/oncall/guards.py --base origin/main [--max-lines 300] [--max-files 8]

Exit 0 = the commit on top of ``base`` may ship; 1 = it may not (reasons printed).
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass, field

TRAILER = "On-call-Incident:"
ROLLBACK_TRAILER = "Rollback-To:"

# never changed by an unattended fix: the deploy path, CI, the on-call agent itself, dependencies
PROTECTED = (".github/", "scripts/", "job_agent/oncall/", "pyproject.toml", "config/employer_policies.yaml",
             ".gitignore", "LICENSE", "data/", "secrets/", ".env")

# safety rails: a changed line (outside tests) that mentions one of these needs a person
SAFETY = re.compile(
    r"live_mode|enable_live|disable_live|SUBMIT REAL|\bKILL\b|killed\(|daily_limit|per_company|company_cooldown|"
    r"mark_submit_clicked|possibly_submitted|SUBMISSION_UNCERTAIN|attestation|redact|max_attempts|"
    r"api_budget|anthropic_daily_usd|anthropic_monthly_usd|bypass|stealth|solve_captcha", re.I)

SKIP_ADDED = re.compile(r"pytest\.mark\.(skip|skipif|xfail)|pytest\.(skip|xfail)\(|unittest\.skip|"
                        r"--deselect|-k\s+['\"]?not\b|__test__\s*=\s*False", re.I)


@dataclass
class FileDiff:
    path: str
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    new_file: bool = False
    deleted: bool = False
    binary: bool = False


def parse_diff(text: str) -> list[FileDiff]:
    files: list[FileDiff] = []
    cur: FileDiff | None = None
    for line in text.splitlines():
        if line.startswith("diff --git "):
            m = re.match(r"diff --git a/(.+?) b/(.+)$", line)
            cur = FileDiff(path=(m.group(2) if m else line.split()[-1][2:]))
            files.append(cur)
        elif cur is None:
            continue
        elif line.startswith("new file mode"):
            cur.new_file = True
        elif line.startswith("deleted file mode"):
            cur.deleted = True
        elif line.startswith("Binary files") or line.startswith("GIT binary patch"):
            cur.binary = True
        elif line.startswith(("+++", "---")):
            continue
        elif line.startswith("+"):
            cur.added.append(line[1:])
        elif line.startswith("-"):
            cur.removed.append(line[1:])
    return files


def is_test(path: str) -> bool:
    return path.startswith("tests/") or bool(re.search(r"(^|/)test_[^/]*\.py$", path))


def check(diff_text: str, mode: str = "fix", max_lines: int = 300, max_files: int = 8) -> list[str]:
    """Reasons the change may not ship unattended (empty = it may). mode: fix | revert."""
    files = parse_diff(diff_text)
    bad: list[str] = []
    if not files:
        return ["the change is empty"]
    lines = sum(len(f.added) + len(f.removed) for f in files)
    if mode == "fix":
        if lines > max_lines:
            bad.append(f"{lines} changed lines (the limit is {max_lines})")
        if len(files) > max_files:
            bad.append(f"{len(files)} files changed (the limit is {max_files})")
    for f in files:
        if any(f.path == p.rstrip("/") or f.path.startswith(p) for p in PROTECTED):
            bad.append(f"{f.path} is protected (deploy, CI, on-call or dependency files need a person)")
        if f.binary:
            bad.append(f"{f.path} is a binary file")
        if is_test(f.path):
            if f.deleted:
                bad.append(f"{f.path}: deletes a test file")
            gone = [ln for ln in f.removed if re.match(r"\s*(async\s+)?def test_", ln)]
            kept = {ln.strip() for ln in f.added}
            gone = [ln for ln in gone if ln.strip() not in kept]
            if gone and mode == "fix":
                bad.append(f"{f.path}: removes test(s) {', '.join(ln.strip()[:60] for ln in gone[:3])}")
            asserts_gone = [ln for ln in f.removed if re.match(r"\s*assert\b", ln) and ln.strip() not in kept]
            if asserts_gone and mode == "fix":
                bad.append(f"{f.path}: removes or changes {len(asserts_gone)} existing assertion(s)")
            if any(SKIP_ADDED.search(ln) for ln in f.added):
                bad.append(f"{f.path}: skips or expects-to-fail a test")
        else:
            hits = sorted({m.group(0) for ln in f.added + f.removed for m in [SAFETY.search(ln)] if m})
            if hits and mode == "fix":
                bad.append(f"{f.path}: touches a safety rail ({', '.join(hits[:4])})")
    if mode == "fix":
        if not any(is_test(f.path) and f.added for f in files):
            bad.append("no regression test added")
        if not any(not is_test(f.path) for f in files):
            bad.append("only tests changed: nothing was fixed")
    return bad


def _git(*args: str) -> str:
    cp = subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if cp.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {cp.stderr.strip()[:300]}")
    return cp.stdout


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="origin/main")
    ap.add_argument("--max-lines", type=int, default=300)
    ap.add_argument("--max-files", type=int, default=8)
    a = ap.parse_args(argv)
    bad = []
    count = _git("rev-list", "--count", f"{a.base}..HEAD").strip()
    if count != "1":
        bad.append(f"expected exactly one commit on top of {a.base}, found {count}")
    if _git("rev-parse", "HEAD~1").strip() != _git("rev-parse", a.base).strip():
        bad.append(f"the commit is not directly on top of {a.base} (main moved: the fix must be redone)")
    msg = _git("log", "-1", "--format=%B")
    if TRAILER not in msg:
        bad.append(f"the commit message has no '{TRAILER}' line: not an on-call commit")
    mode = "revert" if msg.startswith("Revert ") else "fix"
    rb = re.search(ROLLBACK_TRAILER + r"\s*([0-9a-f]{40})", msg)
    if rb:  # back to an earlier version of main that applied better: the tree must be exactly that version
        to = rb.group(1)
        if subprocess.run(["git", "merge-base", "--is-ancestor", to, a.base]).returncode != 0:
            bad.append(f"{to[:8]} is not an earlier version of main")
        elif _git("diff", "--name-only", to, "HEAD", "--", ".", ":(exclude)docs/regressions").strip():
            bad.append("a rollback must restore the earlier version exactly (only docs/regressions may differ)")
        elif subprocess.run(["git", "cat-file", "-e", f"{to}:job_agent/oncall/guards.py"]).returncode != 0:
            bad.append("rolling back that far would remove the on-call agent")
        changed = parse_diff(_git("diff", "--no-color", f"{a.base}..HEAD", "--", "docs/regressions"))
        if any(f.removed for f in changed):
            bad.append("a rollback may only add regression write-ups")
        for b in bad:
            print("BLOCKED:", b)
        print("ok: on-call rollback may ship" if not bad else "")
        return 1 if bad else 0
    if mode == "revert":
        m = re.search(r"This reverts commit ([0-9a-f]{7,40})", msg)
        if not m or TRAILER not in _git("log", "-1", "--format=%B", m.group(1)):
            bad.append("a revert must undo an on-call commit")
    bad += check(_git("diff", "--no-color", "--no-ext-diff", f"{a.base}..HEAD"), mode, a.max_lines, a.max_files)
    for b in bad:
        print("BLOCKED:", b)
    if not bad:
        print(f"ok: on-call {mode} may ship")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
