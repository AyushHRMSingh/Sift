import json

import pandas as pd

from jobfinder import linkedin, store, wellfound
from jobfinder.scan import run_scan


def listing(*jobs):
    data = {"ROOT_QUERY": {}}
    for i, (title, places, comp, posted) in enumerate(jobs):
        data[f"JobListingSearchResult:{i}"] = {"id": str(i), "slug": "role", "title": title, "locationNames": places,
                                               "jobType": "full-time", "compensation": comp, "liveStartAt": posted,
                                               "remote": False}
        data[f"StartupResult:{i}"] = {"name": f"Startup {i}", "highlightedJobListings": [{"__ref": f"JobListingSearchResult:{i}"}]}
    blob = json.dumps({"props": {"pageProps": {"apolloState": {"data": data}}}})
    return f'<html><script id="__NEXT_DATA__" type="application/json">{blob}</script></html>'


JOB = ('<script type="application/ld+json">' + json.dumps({
    "@type": "JobPosting", "description": "<p>We use <b>Python</b> and Django.</p>",
    "experienceRequirements": {"monthsOfExperience": 24}}) + "</script>")
NOW = int(pd.Timestamp.now("UTC").timestamp())


def test_comp_and_slugs():
    assert wellfound.parse_comp("₹15L – ₹30L • 0.1%") == {"min_amount": 1.5e6, "max_amount": 3e6, "currency": "INR", "interval": "yearly"}
    assert wellfound.parse_comp("$40k – $100k")["max_amount"] == 100000
    assert wellfound.parse_comp("₹60,000 – ₹80,000 • No equity")["interval"] is None
    assert wellfound.parse_comp("Unpaid") == {}
    assert [wellfound.role_for(t) for t in ("react developer", "SDE 1", "full stack developer", "devops engineer")] == \
        ["frontend-engineer", "software-engineer", "full-stack-engineer", "devops-engineer"]
    assert wellfound.city_slug("Bangalore") == "bangalore" and wellfound.city_slug("New Delhi") == "delhi"


def test_listing_and_job_page_parse():
    jobs = wellfound.parse_listing(listing(("Backend Engineer", ["Bengaluru", "Bengaluru"], "₹20L – ₹40L", NOW)))
    j = jobs[0]
    assert (j["company"], j["location"], j["job_type"], j["min_amount"]) == ("Startup 0", "Bengaluru", "fulltime", 2e6)
    assert j["job_url"] == "https://wellfound.com/jobs/0-role" and j["site"] == "wellfound"
    page = wellfound.parse_job(JOB)
    assert page["description"].startswith("Experience: 2+ years") and "**Python**" in page["description"]


class Script:
    """A fake client: URL substring -> page."""
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url, params=None):
        self.calls.append((url, params))
        for k, v in self.pages.items():
            if k in url:
                if isinstance(v, Exception):
                    raise v
                return type("R", (), {"text": v})()
        return None


def test_scan_fetches_each_role_page_once_then_job_pages(con):
    c = Script({"/role/l/": listing(("Python Developer", ["Pune"], None, NOW), ("Senior Staff Architect", ["Pune"], None, NOW)),
                "/jobs/": JOB})
    res = run_scan(["python developer", "SDE 1"], ["Pune"], ["wellfound"], full=True, retries=0,
                   sleep=lambda s: None, wellfound_client=lambda: c)
    lists = [u for u, _ in c.calls if "/role/l/" in u]
    assert lists == ["https://wellfound.com/role/l/software-engineer/pune"]  # both terms map to one role page
    assert [u for u, _ in c.calls if "/jobs/" in u] == ["https://wellfound.com/jobs/0-role"]  # only the relevant job
    job = store.get_job(con, "https://wellfound.com/jobs/0-role")
    assert res["added"] == 1 and job["exp_min"] == 2 and "Django" in job["skills"] and job["apply_mode"] == "wellfound"


def test_refusing_wellfound_leaves_every_search_for_the_next_round(con):
    c = Script({"/role/l/": linkedin.Blocked("status 403, 9 times in a row")})
    res = run_scan(["python developer", "react developer"], ["Pune"], ["wellfound"], full=True, retries=0,
                   sleep=lambda s: None, wellfound_client=lambda: c)
    assert len(res["errors"]) == 2 and all("Wellfound kept refusing" in e for e in res["errors"])


def test_experience_given_as_text():
    html = '<script type="application/ld+json">' + json.dumps({"@type": "JobPosting", "description": "<p>Go</p>",
                                                                "experienceRequirements": "3-5 years"}) + "</script>"
    assert wellfound.parse_job(html)["description"].startswith("Experience: 3-5 years")
