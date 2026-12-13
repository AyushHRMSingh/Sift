import json
import re

import pytest
from fastapi.testclient import TestClient

from jobfinder import store
from jobfinder.web.app import app
from tests.conftest import make_jobs

LOGIN = {"username": "admin", "password": "test-pass"}


@pytest.fixture
def client():
    with TestClient(app, base_url="https://testserver") as c:
        yield c


@pytest.fixture
def authed(client):
    assert client.post("/login", data=LOGIN, follow_redirects=False).status_code == 303
    return client


def cards(page: str) -> list[dict]:
    """The swipe cards sent with the page (the script draws them)."""
    return json.loads(re.search(r'<script type="application/json" id="data"[^>]*>(.*?)</script>', page, re.S).group(1))["jobs"]


def seed():
    con = store.connect()
    store.upsert(con, make_jobs({}, {"title": "Backend Developer", "company": "Beta"}))
    con.close()


def test_pages_require_login(client):
    assert client.get("/", follow_redirects=False).status_code == 303
    assert client.post("/swipe", data={"url": "x", "action": "save"}).status_code == 401
    assert client.get("/healthz").json() == {"ok": True}


def test_login_rejects_bad_credentials():
    from jobfinder.web import auth
    auth._failures.clear()
    with TestClient(app, base_url="https://testserver") as c:
        assert c.post("/login", data={**LOGIN, "password": "nope"}).status_code == 401
        assert c.post("/login", data={"username": "root", "password": "test-pass"}).status_code == 401
    auth._failures.clear()


def test_every_page_renders_empty_and_seeded(authed):
    paths = ["/", "/saved", "/saved?status=applied", "/saved?status=research", "/saved?status=bogus", "/analysis", "/profile", "/scan", "/saved.csv", "/scan/status",
             "/answers", "/answers?ctc=12&monthly=60000&pf=capped&gratuity=0&variable_pct=10", "/answers?ctc=zz&basic_pct=-5"]
    for p in paths:
        assert authed.get(p).status_code == 200, p
    seed()
    for p in paths:
        assert authed.get(p).status_code == 200, p


def test_swipe_save_shows_in_saved_and_undo_restores(authed):
    seed()
    url = cards(authed.get("/").text)[0]["url"]
    assert authed.post("/swipe", data={"url": url, "action": "save"}, follow_redirects=False).status_code == 303
    assert url.rsplit("/", 1)[-1] in authed.get("/saved").text
    authed.post("/undo")
    assert "Nothing here yet" in authed.get("/saved").text


def test_job_status_moves_between_lists_and_rejects_garbage(authed):
    seed()
    url = "https://example.com/job/0"
    authed.post("/swipe", data={"url": url, "action": "save"})
    authed.post("/job/status", data={"url": url, "status": "applied"})
    assert "Backend" not in authed.get("/saved?status=applied").text and "Python Developer" in authed.get("/saved?status=applied").text
    assert authed.post("/job/status", data={"url": url, "status": "zzz"}).status_code == 400
    assert authed.post("/swipe", data={"url": url, "action": "zzz"}).status_code == 400


def test_status_redirect_is_local_only(authed):
    seed()
    for ref, expected in [("https://testserver//evil.com/x", "/saved"), ("https://testserver/saved?status=applied", "/saved?status=applied")]:
        r = authed.post("/job/status", data={"url": "https://example.com/job/0", "status": "saved"},
                        headers={"referer": ref}, follow_redirects=False)
        assert r.headers["location"] == expected


def test_descriptions_are_escaped_and_unsafe_links_neutralised(authed):
    con = store.connect()
    store.upsert(con, make_jobs({"description": "<script>alert(1)</script> Python " * 5, "job_url": "javascript:alert(1)"}))
    con.close()
    page = authed.get("/").text
    assert "<script>alert(1)</script>" not in page and "\\u003cscript\\u003e" in page  # escaped in the card data
    assert 'href="javascript:' not in page and cards(page)[0]["open_url"] == "#"


def test_resume_upload_validation(authed):
    r = authed.post("/profile/resume", files={"file": ("a.pdf", b"not a pdf")}, follow_redirects=False)
    assert r.status_code == 303 and "PDF" in r.headers["location"]


def test_profile_skills_and_years_save(authed):
    authed.post("/profile/skills", data={"skills": ["Python", "NotASkill"], "years": "1.5"})
    con = store.connect()
    assert store.load_profile(con)[1] == ["Python"] and store.get_kv(con, "years") == 1.5
    con.close()


def test_blocked_companies_leave_the_queue_and_can_be_unblocked(authed):
    con = store.connect()
    store.upsert(con, make_jobs({"company": "Acme Technologies Pvt Ltd"}, {"title": "Backend Developer", "company": "Beta"}))
    con.close()
    assert "Acme Technologies" in authed.get("/").text
    authed.post("/block", data={"company": "Acme Technologies Pvt Ltd"})
    page = authed.get("/").text
    assert "Acme" not in page and "Beta" in page
    assert authed.post("/api/queue", json={}).json()["left"] == 1
    # the Profile list matches after normalising, ignores blanks and repeats, and empties to unblock
    authed.post("/profile/blocked", data={"companies": "beta\n\n  BETA inc \nacme"})
    con = store.connect()
    assert store.blocked_companies(con) == ["beta", "acme"]
    con.close()
    assert "Beta" not in authed.get("/").text and "beta\nacme" in authed.get("/profile").text
    authed.post("/profile/blocked", data={"companies": ""})
    assert authed.post("/api/queue", json={}).json()["left"] == 2


def test_blocking_from_a_list_card_hides_jobs_but_keeps_them_and_spares_applications(authed):
    con = store.connect()
    store.upsert(con, make_jobs({"company": "Acme"}, {"title": "Backend Developer", "company": "Acme Inc"},
                                {"title": "Data Engineer", "company": "Acme"}, {"title": "Frontend Developer", "company": "Beta"}))
    urls = [f"https://example.com/job/{i}" for i in range(4)]
    store.set_status(con, urls[0], "saved")
    store.set_status(con, urls[1], "research")
    store.set_status(con, urls[2], "applied")
    store.set_status(con, urls[3], "saved")
    con.close()
    page = authed.get("/saved?status=saved").text
    assert "Block company" in page and "Block company" not in authed.get("/saved?status=applied").text
    r = authed.post("/block", data={"company": "Acme"}, headers={"referer": "https://testserver/saved?status=saved"},
                    follow_redirects=False)
    assert r.headers["location"] == "/saved?status=saved"
    page = authed.get("/saved?status=saved").text
    assert "Python Developer" not in page and "Frontend Developer" in page
    assert "Backend Developer" not in authed.get("/saved?status=research").text
    assert "Data Engineer" in authed.get("/saved?status=applied").text  # applications already sent stay
    con = store.connect()
    c = store.counts(con)
    assert (c["saved"], c["research"], c["applied"]) == (1, 0, 1)
    assert store.get_job(con, urls[0])["status"] == "saved"  # nothing deleted or moved
    con.close()
    authed.post("/profile/blocked", data={"companies": ""})
    assert "Python Developer" in authed.get("/saved?status=saved").text


def test_scan_config_is_clamped_and_saved(authed):
    authed.post("/scan/config", data={"enabled": "on", "interval_hours": "0", "cities": ["Pune", "Atlantis"], "sites": ["indeed"],
                                      "queries": ["SDE 1"], "extra": "go dev\n", "results": "9999", "days": "-4"})
    con = store.connect()
    cfg = store.get_kv(con, "scan_config")
    con.close()
    assert cfg["cities"] == ["Pune"] and cfg["interval_hours"] == 0.25 and cfg["results"] == 100 and cfg["days"] == 1
    assert cfg["queries"] == ["SDE 1", "go dev"]


def test_scan_page_labels_the_active_scan_running_and_older_unfinished_ones_interrupted(authed, monkeypatch):
    from jobfinder.web import scheduler
    con = store.connect()
    con.execute("INSERT INTO scans (started) VALUES ('2026-11-04T21:21:00')")
    con.execute("INSERT INTO scans (started) VALUES ('2026-11-04T21:53:00')")
    con.commit()
    con.close()
    monkeypatch.setitem(scheduler.state, "running", True)
    page = authed.get("/scan").text
    assert page.count("running</span>") == 1 and page.count("interrupted</span>") == 1
    assert page.index("21:53") < page.index("running</span>") < page.index("21:21") < page.index("interrupted</span>")
    monkeypatch.setitem(scheduler.state, "running", False)
    assert authed.get("/scan").text.count("interrupted</span>") == 2


def test_research_action_files_job_under_research_not_to_apply(authed):
    seed()
    url = "https://example.com/job/0"
    assert authed.post("/swipe", data={"url": url, "action": "research"}, follow_redirects=False).status_code == 303
    assert "Python Developer" in authed.get("/saved?status=research").text
    assert "Python Developer" not in authed.get("/saved").text            # not in the apply queue
    assert store.counts(store.connect())["research"] == 1
    authed.post("/undo")
    assert "Python Developer" not in authed.get("/saved?status=research").text
    authed.post("/swipe", data={"url": url, "action": "research"})
    authed.post("/job/status", data={"url": url, "status": "saved"})      # promote to apply
    assert "Python Developer" in authed.get("/saved").text


def test_api_queue_swipe_and_stale_check(client):
    import pandas as pd  # noqa: F401
    con = store.connect()
    store.upsert(con, make_jobs({"job_url": "https://x/1"}, {"job_url": "https://x/2", "title": "Java Developer"}))
    con.close()
    assert client.post("/api/queue", json={}).status_code == 401
    assert client.post("/api/login", json={"username": "admin", "password": "nope"}).status_code == 401
    assert client.post("/api/login", json={"username": "admin", "password": "test-pass"}).status_code == 200
    q = client.post("/api/queue", json={"limit": 5}).json()
    urls = [j["url"] for j in q["jobs"]]
    assert sorted(urls) == ["https://x/1", "https://x/2"] and q["left"] == 2
    assert {"title", "description", "skills", "match", "missing"} <= set(q["jobs"][0])
    assert client.post("/api/queue", json={"exclude": urls[:1]}).json()["jobs"][0]["url"] == urls[1]
    # swipe one on the "phone"; another is filed on the web meanwhile -> reported stale
    con = store.connect(); store.set_status(con, urls[1], "saved"); con.close()
    r = client.post("/api/swipe", json={"url": urls[0], "action": "pass", "held": urls}).json()
    assert r["ok"] and set(r["stale"]) == set(urls) and r["left"] == 0
    r = client.post("/api/swipe", json={"url": urls[0], "action": "undo", "held": urls}).json()
    assert r["stale"] == [urls[1]] and r["left"] == 1
    assert client.post("/api/swipe", json={"url": urls[0], "action": "bogus"}).status_code == 400
    # app start-up check: limit 0 only reports which held jobs went stale, no new jobs
    r = client.post("/api/queue", json={"limit": 0, "exclude": urls}).json()
    assert r == {"left": 1, "jobs": [], "stale": [urls[1]]}
    r = client.post("/api/queue", json={"limit": 5, "exclude": urls[:1]}).json()
    assert r["stale"] == [] and r["jobs"] == []


def test_startup_drops_scan_cut_off_by_restart(con):
    con.execute("INSERT INTO scans (started, finished) VALUES ('2026-12-01T00:00:00+00:00', '2026-12-01T00:10:00+00:00')")
    con.execute("INSERT INTO scans (started) VALUES (?)", (store.now(),))
    con.commit()
    with TestClient(app, base_url="https://testserver"):
        pass
    assert store.last_scan(con)["finished"] == "2026-12-01T00:10:00+00:00"


def test_answer_bank_saves_and_shows_copy_chips_on_saved_jobs(authed):
    seed()
    assert "Save your CTC" not in authed.get("/saved").text  # empty list: no cards
    authed.post("/swipe", data={"url": "https://example.com/job/0", "action": "save"})
    assert "Save your CTC" in authed.get("/saved").text
    r = authed.post("/answers", data={"current_ctc": "6.5 LPA", "notice": "30 days", "linkedin": "https://linkedin.com/in/x",
                                       "evil": "<script>"}, follow_redirects=False)
    assert r.status_code == 303
    page = authed.get("/answers").text
    assert 'value="6.5 LPA"' in page and "In hand per month" in page   # current CTC fills the calculator
    assert "you could join around" in page and "a 20% raise is 7.8 LPA" in page
    saved = authed.get("/saved").text
    assert 'data-copy="6.5 LPA"' in saved and 'data-copy="30 days"' in saved and "evil" not in saved
    assert "ask for about" in authed.get("/answers?monthly=50000").text


def test_description_headings_get_their_own_lines():
    from jobfinder.web.filters import plain
    text = ("Company Description Novosalus Technologies is a technology solutions provider in Pune.\n"
            "Role Description This is a full-time, on-site Web Developer role based in Pune. Requirements: 2 years\n"
            "**Qualifications**  \n\n* Candidates should possess skills in Front-End Development.\n"
            "Benefits To Help You Thrive\nGood to Have Skills/Project Experience/Certifications:\n"
            "Experience with React. Skills are a plus.")
    assert plain(text) == (
        "Company Description\nNovosalus Technologies is a technology solutions provider in Pune.\n\n"
        "Role Description\nThis is a full-time, on-site Web Developer role based in Pune.\n\nRequirements:\n2 years\n\n"
        "Qualifications\n- Candidates should possess skills in Front-End Development.\n"
        "Benefits To Help You Thrive\nGood to Have Skills/Project Experience/Certifications:\n"  # longer headings stay whole
        "Experience with React. Skills are a plus.")
