"""Applying: direct apply links, worth-applying order, and the application tracker."""
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from jobfinder import matching, store
from jobfinder.web import filters
from jobfinder.web.app import app
from tests.conftest import make_jobs

LOGIN = {"username": "admin", "password": "test-pass"}


@pytest.fixture
def authed():
    with TestClient(app, base_url="https://testserver") as c:
        assert c.post("/login", data=LOGIN, follow_redirects=False).status_code == 303
        yield c


def _ago(con, url, days, col="stage_at"):
    con.execute(f"UPDATE jobs SET {col}=? WHERE job_url=?",
                ((datetime.now(timezone.utc) - timedelta(days=days)).isoformat(), url))
    con.commit()


# ---------------------------------------------------------------- posting facts
def test_applicants_refresh_and_apply_link_only_fills_gaps(con):
    url = "https://example.com/job/0"
    store.upsert(con, make_jobs({"applicants": 12, "apply_mode": "offsite"}))
    store.upsert(con, make_jobs({"applicants": 80.0, "apply_url": "https://acme.example/apply", "apply_mode": "easy"}))
    store.upsert(con, make_jobs({"apply_url": "https://elsewhere.example"}))
    job = store.get_job(con, url)
    assert job["applicants"] == 80  # the latest count, stored as a number
    assert (job["apply_url"], job["apply_mode"]) == ("https://acme.example/apply", "offsite")


def test_crowded_and_reposted_jobs_sink_within_a_day():
    today = pd.Timestamp.now().normalize()
    df = pd.DataFrame({"job_url": list("abcd"), "match_%": [80, 75, 80, 60], "applicants": [250, 10, None, 0],
                       "reposted": [0, 0, 1, 0], "date_posted": [today] * 4,
                       "first_seen": [store.now()] * 4})
    assert matching.order(df)["job_url"].tolist() == ["b", "c", "d", "a"]  # 75, 80-15, 60, 80-25
    yesterday = df.assign(date_posted=today - pd.Timedelta(days=1), job_url=["y"] * 4).iloc[[1]]
    assert matching.order(pd.concat([yesterday.assign(**{"match_%": 99, "applicants": 0}), df]))["job_url"].iloc[0] == "b"


def test_filters_for_apply_links_and_crowds():
    assert filters.apply_link({"job_url": "https://li/1", "apply_url": "https://acme/apply"}) == "https://acme/apply"
    assert filters.apply_link({"job_url": "https://li/1", "apply_url": None}) == "https://li/1"
    assert filters.apply_link({"job_url": "javascript:alert(1)"}) == "#"
    assert "Acme+careers" in filters.careers_search({"company": "Acme", "title": "SDE"})
    assert [filters.applicants(n) for n in (0, 56, 201, None, "x")] == \
        ["under 25 applicants", "56 applicants", "200+ applicants", "", ""]


# ---------------------------------------------------------------- tracker
def test_applied_date_is_kept_through_later_stages(con):
    url = "https://example.com/job/0"
    store.upsert(con, make_jobs({}))
    store.set_status(con, url, "saved")
    assert store.get_job(con, url)["applied_at"] is None
    store.set_status(con, url, "applied")
    first = store.get_job(con, url)["applied_at"]
    store.set_status(con, url, "interviewing")
    job = store.get_job(con, url)
    assert job["applied_at"] == first and job["stage_at"] >= first and job["status"] == "interviewing"


def test_quiet_applications_need_a_follow_up_until_you_chase_them(con):
    store.upsert(con, make_jobs({"title": "A"}, {"title": "B"}, {"title": "C"}))
    a, b, c = (f"https://example.com/job/{i}" for i in range(3))
    for u in (a, b, c):
        store.set_status(con, u, "applied")
    _ago(con, a, 8), _ago(con, b, 3)
    store.set_status(con, c, "closed"), _ago(con, c, 30)
    assert store.follow_ups(con) == [a]  # b is recent, c is over
    store.followed_up(con, a)
    assert store.follow_ups(con) == []
    _ago(con, a, 8, "followed_up_at")
    assert store.follow_ups(con) == [a]  # still nothing a week after chasing


def test_company_history_matches_name_variants(con):
    store.upsert(con, make_jobs({"company": "Acme Technologies Pvt Ltd", "title": "A"}, {"company": "ACME", "title": "B"}))
    store.set_status(con, "https://example.com/job/0", "applied")
    history = store.applied_companies(con)
    note = store.company_note(history, "Acme")
    assert note == {"n": 1, "days": 0}
    assert store.company_note(history, "Globex") is None


# ---------------------------------------------------------------- pages
def test_saved_page_shows_apply_links_funnel_and_follow_ups(authed):
    con = store.connect()
    store.upsert(con, make_jobs({"title": "Saved One", "apply_url": "https://acme.example/apply", "applicants": 0},
                                {"title": "Old App", "company": "Acme"},
                                {"title": "LinkedIn Offsite", "company": "Globex", "apply_mode": "offsite"}))
    store.set_status(con, "https://example.com/job/0", "saved")
    store.set_status(con, "https://example.com/job/1", "applied")
    store.set_status(con, "https://example.com/job/2", "saved")
    _ago(con, "https://example.com/job/1", 9)
    con.close()

    page = authed.get("/saved").text
    assert "Apply on company site" in page and "https://acme.example/apply" in page and "under 25 applicants" in page
    assert "Find on careers site" in page and "Globex+careers" in page
    assert "You applied to Acme" in page  # Saved One is at Acme too
    assert "1 to follow up" in page and "1 applied" in page

    applied = authed.get("/saved?status=applied").text
    assert "Quiet for a week" in applied and "Got a reply / interview" in applied
    r = authed.post("/job/followed", data={"url": "https://example.com/job/1"},
                    headers={"referer": "https://testserver/saved?status=applied"}, follow_redirects=False)
    assert r.status_code == 303
    assert "Quiet for a week" not in authed.get("/saved?status=applied").text

    authed.post("/job/status", data={"url": "https://example.com/job/1", "status": "interviewing"})
    assert "Old App" in authed.get("/saved?status=interviewing").text
    assert "applied" in authed.get("/saved.csv?status=interviewing").text.splitlines()[0]


def test_swipe_card_shows_crowd_and_company_warning(authed):
    con = store.connect()
    store.upsert(con, make_jobs({"title": "Earlier", "company": "Acme"},
                                {"title": "Python Developer Two", "company": "Acme Pvt Ltd", "applicants": 56,
                                 "apply_mode": "easy"}))
    store.set_status(con, "https://example.com/job/0", "applied")
    con.close()
    from tests.test_web import cards
    job = cards(authed.get("/").text)[0]
    assert job["applicants_text"] == "56 applicants" and job["apply_note"] == "Easy Apply"
    assert job["company_note"] == {"n": 1, "days": 0}
