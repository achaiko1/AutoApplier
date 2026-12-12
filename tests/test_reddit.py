from job_agent.sources.feeds import reddit_ats_links

FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>ExampleCo hiring new grads in NYC</title>
<content type="html">&lt;p&gt;Apply here &lt;a href="https://job-boards.greenhouse.io/exampleco/jobs/123"&gt;link&lt;/a&gt;
and https://jobs.ashbyhq.com/sampleinc &lt;/p&gt;</content></entry>
<entry><title>Rant</title><content type="html">no links</content></entry>
</feed>"""


def test_reddit_feed_ats_links():
    links = reddit_ats_links(FEED)
    urls = [u for _, u in links]
    assert any("greenhouse.io/exampleco" in u for u in urls)
    assert any("ashbyhq.com/sampleinc" in u for u in urls)
    assert reddit_ats_links("not xml") == []
