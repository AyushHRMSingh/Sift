"""Salary: captured from the scrape, stored (with migration), formatted per region, shown in the UI."""
import sqlite3

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from jobfinder import packs, scan, store
from jobfinder.web.app import app
from tests.conftest import make_jobs

PAY = {"min_amount": 800_000.0, "max_amount": 1_200_000.0, "currency": "INR", "interval": "yearly"}


@pytest.fixture
def authed():
    with TestClient(app, base_url="https://testserver") as c:
        assert c.post("/login", data={"username": "admin", "password": "test-pass"}, follow_redirects=False).status_code == 303
        yield c


def pay_of(con, url):
    return con.execute("SELECT min_amount, max_amount, currency, interval FROM jobs WHERE job_url=?", (url,)).fetchone()


# ---------------------------------------------------------------- formatting
@pytest.mark.parametrize("lo, hi, cur, interval, text", [
    (800_000, 1_200_000, "INR", "yearly", "₹8–12 LPA"),
    (50_000, 70_000, "INR", "monthly", "₹6–8.4 LPA"),
    (50_000, None, "INR", None, "₹6+ LPA"),                 # no period: small figure taken as monthly
    (None, 1_500_000, "INR", "yearly", "up to ₹15 LPA"),
    (900_000, 900_000, "INR", "yearly", "₹9 LPA"),
    (120_000, 150_000, "USD", "yearly", "$120,000–150,000 /yr"),
    (40, 55, "USD", "hourly", "$40–55 /hr"),
    (3_000, None, "CHF", "monthly", "3,000+ CHF /mo"),
])
def test_pay_text_formats_for_region(lo, hi, cur, interval, text):
    assert packs.active().region.pay_text(lo, hi, cur, interval) == text


@pytest.mark.parametrize("lo, hi", [(None, None), ("None", None), (float("nan"), float("nan")), (0, 0), ("", "")])
def test_pay_text_is_none_without_salary(lo, hi):
    assert packs.active().region.pay_text(lo, hi, "INR", "yearly") is None


def test_annual_salary_uses_posted_interval():
    r = packs.active().region
    assert r.annual_salary(150_000, "INR", "yearly") == 150_000    # would be guessed monthly without the period
    assert r.annual_salary(60_000, "INR", "monthly") == 720_000
    assert r.annual_salary(150_000, "INR") == 1_800_000


# ---------------------------------------------------------------- storage
def test_upsert_stores_salary_and_interval(con):
    store.upsert(con, make_jobs(PAY, {"title": "Backend Developer", "company": "Beta", "min_amount": float("nan"),
                                      "max_amount": float("nan"), "interval": None}))
    assert pay_of(con, "https://example.com/job/0") == ("800000.0", "1200000.0", "INR", "yearly")
    assert pay_of(con, "https://example.com/job/1") == (None, None, None, None)


def test_resighting_fills_missing_salary_but_never_overwrites(con):
    store.upsert(con, make_jobs({}))
    store.upsert(con, make_jobs(PAY))
    assert pay_of(con, "https://example.com/job/0")[0] == "800000.0"
    store.upsert(con, make_jobs({**PAY, "min_amount": 1.0}))
    assert pay_of(con, "https://example.com/job/0")[0] == "800000.0"


def test_duplicate_from_another_board_brings_its_salary(con):
    store.upsert(con, make_jobs({"site": "indeed"}))
    df = make_jobs(PAY)
    df["job_url"] = "https://other.example.com/x"
    store.upsert(con, df)
    assert con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    assert pay_of(con, "https://example.com/job/0")[3] == "yearly"


def test_existing_database_gains_interval_column_and_keeps_rows():
    old_cols = [c for c in store.COLS if c != "interval"]
    raw = sqlite3.connect(store.DB_PATH)
    raw.execute(f"CREATE TABLE jobs ({', '.join(f'{c} TEXT' for c in old_cols if c != 'job_url')}, job_url TEXT PRIMARY KEY, "
                "first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'new')")
    raw.execute("INSERT INTO jobs (job_url, title, min_amount, currency, first_seen, last_seen) VALUES (?,?,?,?,?,?)",
                ("https://old/1", "Python Developer", "600000", "INR", "t", "t"))
    raw.commit()
    raw.close()
    con = store.connect()
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(jobs)")}
        assert "interval" in cols
        assert pay_of(con, "https://old/1") == ("600000", None, "INR", None)
        store.connect().close()  # running the migration again is harmless
    finally:
        con.close()


def test_scan_stores_salary_from_scraper(monkeypatch, con):
    scraped = make_jobs({**PAY, "location": "Pune, Maharashtra, India"})
    monkeypatch.setattr(scan, "scrape_jobs", lambda **kw: scraped.drop(columns=["search_city", "search_term"]))
    out = scan.run_scan(["python developer"], ["Pune"], ["linkedin"], pause=0)
    assert out["added"] == 1 and not out["errors"]
    assert pay_of(con, "https://example.com/job/0") == ("800000.0", "1200000.0", "INR", "yearly")


# ---------------------------------------------------------------- UI
def test_swipe_card_and_saved_list_show_salary(authed):
    con = store.connect()
    store.upsert(con, make_jobs(PAY))
    con.close()
    assert "₹8–12 LPA" in authed.get("/").text
    con = store.connect()
    store.set_status(con, "https://example.com/job/0", "saved")
    con.close()
    assert "₹8–12 LPA" in authed.get("/saved").text
    assert "₹8–12 LPA" in authed.get("/saved.csv").text


def test_no_salary_shows_nothing(authed):
    con = store.connect()
    store.upsert(con, make_jobs({}))
    store.set_status(con, "https://example.com/job/0", "saved")
    con.close()
    page = authed.get("/saved").text
    assert 'class="pay"' not in page and "LPA" not in page
    con = store.connect()
    store.set_status(con, "https://example.com/job/0", "new")
    con.close()
    page = authed.get("/").text
    assert 'class="pay"' not in page and "None" not in page
