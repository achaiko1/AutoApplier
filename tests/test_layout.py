"""In-place resume tailoring keeps the candidate's own page and only rewrites the edited lines."""
from pathlib import Path

from job_agent.apply.pdf import Doc
from job_agent.profile.layout import apply, parse, plan

BULLET = ("Built a market data service in C++ that distributes quotes to clients over TCP with low latency "
          "and validates every order before routing.")


def _resume(path: Path) -> Path:
    d = Doc(margin=54, top=750)
    d.line("Test Candidate", size=13, bold=True)
    d.space(6)
    d.line("Summary", size=13, bold=True)
    d.para("Software engineer who builds backend systems in C++ and Python.", size=11)
    d.space(6)
    d.line("Work Experience", size=13, bold=True)
    d.line("Engineer Intern - Example Exchange | June 2025 - August 2025", size=11, bold=True)
    d.para(BULLET, size=11, indent=18, bullet="-")
    d.para("Wrote Python scripts that generate reports for the operations team every day.", size=11, indent=18, bullet="-")
    d.space(6)
    d.line("Education", size=13, bold=True)
    d.line("B.S. Computer Science", size=11, bold=True)
    d.para("Relevant Courses: Algorithms, Systems Programming, Databases", size=11, indent=18, bullet="-")
    return d.save(path)


def _text(path: Path) -> str:
    import pdfplumber
    with pdfplumber.open(str(path)) as pdf:
        assert len(pdf.pages) == 1
        return pdf.pages[0].extract_text()


def test_edit_in_place_replaces_only_that_bullet(tmp_path):
    src = _resume(tmp_path / "r.pdf")
    lay = parse(src)
    assert lay and [b.kind for b in lay.blocks] == ["para", "bullet", "bullet", "bullet"]
    new = BULLET.replace("with low latency", "at low latency").replace("distributes quotes", "distributes market quotes")
    e = plan(lay, new, BULLET)
    assert e is not None
    out = apply(lay, [e], tmp_path / "out.pdf")
    txt = " ".join(_text(out).split())
    assert "distributes market quotes" in txt and "distributes quotes" not in txt  # old wording removed, not hidden
    assert "Relevant Courses: Algorithms" in txt and "Wrote Python scripts" in txt  # everything else kept


def test_rewrite_that_changes_line_count_is_refused(tmp_path):
    lay = parse(_resume(tmp_path / "r.pdf"))
    assert plan(lay, BULLET + " " + BULLET, BULLET) is None  # would push the page down
    assert plan(lay, "Built a C++ service.", BULLET) is None  # would leave a blank line
    assert plan(lay, BULLET, BULLET) is None  # no change: no edit
