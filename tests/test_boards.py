"""Job boards and new-grad lists: parsing and ATS hand-off (2026-12-11)."""
from job_agent.config import Settings
from job_agent.sources.base import SourceContext
from job_agent.sources.boards import NewGradLists, _pick_location, parse_list

HTML = """<table><tbody>
<tr><td><strong><a href="https://simplify.jobs/c/Acme">🔥 Acme</a></strong></td><td>Software Engineer New Grad</td>
<td><details><summary><strong>2 locations</strong></summary>SF</br>NYC</details></td>
<td><div><a href="https://jobs.ashbyhq.com/acme/6186933a-249f-4700-a690-ebc621a24baf/application?embed=true"><img alt="Apply"></a>
<a href="https://simplify.jobs/p/x"><img alt="Simplify"></a></div></td><td>2d</td></tr>
<tr><td>↳</td><td>Data Engineer New Grad</td><td>Remote in USA</td>
<td><a href="https://boards.greenhouse.io/acme/jobs/123"><img alt="Apply"></a></td><td>0d</td></tr>
<tr><td>Closed Co</td><td>SWE</td><td>Boston, MA</td><td>🔒</td><td>9d</td></tr>
</tbody></table>"""

MD = """| Company | Position | Location | Salary | Posting | Age |
|---|---|---|---|---|---|
| <a href="https://www.beta.com"><strong>Beta</strong></a> | Software Engineer I | New York City, NY | $150k/yr | <a href="https://job-boards.greenhouse.io/beta/jobs/555"><img alt="Apply"></a> | 1d |
"""


def test_parse_html_list():
    rows = parse_list(HTML)
    assert [r["company"] for r in rows] == ["Acme", "Acme"]
    assert rows[0]["location"] == "New York, NY" and rows[1]["location"] == "Remote in USA"


def test_parse_markdown_list():
    rows = parse_list(MD)
    assert rows[0]["company"] == "Beta" and rows[0]["location"] == "New York City, NY"


def test_pick_location_prefers_candidate_area():
    assert _pick_location("Seattle, WA</br>Jersey City, NJ") == "Jersey City, NJ"


class Http:
    def get_text(self, url, **k):
        return HTML if "Simplify" in url else MD


def test_lists_feed_ats_postings_and_registry():
    found = []
    ctx = SourceContext(http=Http(), store=None, settings=Settings(),
                        on_ats_found=lambda a, s, n: found.append((a, s)))
    jobs = list(NewGradLists(ctx).fetch())
    assert {j.ats for j in jobs} == {"ashby", "greenhouse"}
    assert ("ashby", "acme") in found and ("greenhouse", "beta") in found
    assert all(j.posted_at for j in jobs)


def test_arbeitnow_source():
    from job_agent.sources.boards import Arbeitnow

    class FakeHttp:
        def get_json(self, url, params=None):
            return {"data": [{"slug": "a1", "company_name": "Gamma", "title": "Software Engineer", "location": "New York",
                              "remote": False, "url": "https://boards.greenhouse.io/gamma/jobs/9", "description": "x",
                              "created_at": 1765497600},
                             {"slug": "a2", "company_name": "Delta", "title": "Sales Manager", "location": "Berlin",
                              "remote": False, "url": "https://x", "description": "", "created_at": 1765497600}],
                    "links": {"next": None}}

    ctx = SourceContext(http=FakeHttp(), store=None, settings=Settings(), title_filter=lambda t: "engineer" in t.lower())
    jobs = list(Arbeitnow(ctx).fetch())
    assert [j.company for j in jobs] == ["Gamma"] and jobs[0].posted_at is not None


def test_registry_slugs_are_text():
    import yaml
    from pathlib import Path
    d = yaml.safe_load((Path(__file__).parent.parent / "config" / "companies.yaml").read_text(encoding="utf-8"))
    bad = [(a, c) for a, l in d.items() if isinstance(l, list) for c in l if not isinstance(c.get("slug"), str)]
    assert not bad


def test_numeric_slug_in_user_registry_is_read_as_text(data_dir):
    from job_agent.config import ConfigStore
    st = ConfigStore()
    (st.root / "companies.yaml").write_text("greenhouse:\n- slug: 1234\n  name: 99\n", encoding="utf-8")
    c = st.companies()
    assert c["greenhouse"][0]["slug"] == "1234" and st.add_company("greenhouse", "other") is True
