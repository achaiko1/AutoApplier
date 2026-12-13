from job_agent.profile.resume import parse_sections

TEXT = """Test Candidate test@example.com
Summary
Engineer who builds example systems and
small tools.
Tools/Technical Skills
- Languages: Python, C++
Work Experience
Software Engineer Intern (Platform) - Example Corp | Springfield | Jun 2025 - Aug 2025
- Built an example service that handled many
requests per second.
- Wrote tests.
Developer Intern - Sample LLC | Remote | May 2024 - Present
- Automated reports.
Projects
DemoTool: A sample project | Python, SQLite | Dec 2026
- Made a demo that does a thing
well.
Education
Bachelor of Science in Computer Science
"""


def test_parse_sections():
    d = parse_sections(TEXT)
    assert d["summary"] == "Engineer who builds example systems and small tools."
    e = d["experience"]
    assert [x["company"] for x in e] == ["Example Corp", "Sample LLC"]
    assert e[0]["title"] == "Software Engineer Intern (Platform)" and e[0]["start"] == "2025-06" and e[0]["end"] == "2025-08"
    assert e[0]["bullets"] == ["Built an example service that handled many requests per second.", "Wrote tests."]
    assert e[1]["end"] == "present"
    assert d["projects"][0]["name"] == "DemoTool" and d["projects"][0]["bullets"] == ["Made a demo that does a thing well."]
