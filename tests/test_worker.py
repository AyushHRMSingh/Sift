import pandas as pd
import pytest
from fastapi.testclient import TestClient

from jobfinder import descriptions, settings, store
from jobfinder.scan import run_scan
from jobfinder.web.app import app
from jobfinder import worker
from tests.conftest import make_jobs

TOKEN = "t0ken"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "WORKER_TOKEN", TOKEN)
    with TestClient(app, base_url="https://testserver") as c:
        yield c


class FakeSift(worker.Sift):
    """The worker's client, wired straight into the app."""

    def __init__(self, client):
        self.client, self.url = client, "https://testserver/api/worker"

    def call(self, method, path, tries=1, **kw):
        r = self.client.request(method, "/api/worker" + path, headers=AUTH, **kw)
        assert r.status_code == 200, r.text
        return r.json()


def laptop_mode(con, **extra):
    store.set_kv(con, "scan_config", {"scanner": "laptop", "sites": ["linkedin", "indeed"], **extra})


def test_worker_api_needs_the_token(client, monkeypatch):
    assert client.get("/api/worker/config").status_code == 404
    assert client.get("/api/worker/config", headers={"Authorization": "Bearer nope"}).status_code == 404
    monkeypatch.setattr(settings, "WORKER_TOKEN", "")
    assert client.get("/api/worker/config", headers=AUTH).status_code == 404  # no token on the server: API off


def test_server_mode_gives_the_laptop_nothing_to_do(client, con):
    cfg = client.get("/api/worker/config", headers=AUTH).json()
    assert cfg["laptop"] is False and cfg["scan"] is False
    assert store.get_kv(con, "worker_seen")


def test_laptop_scan_uploads_jobs_and_records_the_scan(client, con):
    laptop_mode(con)
    store.set_kv(con, "scan_requested", store.now())
    sift = FakeSift(client)
    cfg = sift.call("GET", "/config")
    assert cfg["scan"] and cfg["manual"] and cfg["pause"] == 10 and cfg["linkedin_full"] is True

    def search(term, city, boards, *a, **kw):
        return make_jobs({"site": boards[0], "title": f"Python Dev {boards[0]}",
                          "job_url": f"https://example.com/{boards[0]}",
                          "date_posted": pd.Timestamp.now().normalize()}), {}

    pages = []

    def linkedin_fetch(client, term, city, n, days, region, details, known):
        return make_jobs({"site": "linkedin", "title": "Python Dev linkedin", "job_url": "https://example.com/linkedin",
                          "date_posted": pd.Timestamp.now().normalize(), "description": None}), True, None

    res = run_scan(["python developer"], ["Pune"], cfg["sites"], full=True, pause=0, retries=0,
                   sleep=lambda s: None, search=search, sink=worker.RemoteSink(sift),
                   linkedin_details=cfg["linkedin_full"], linkedin_client=lambda ip: None, linkedin_fetch=linkedin_fetch,
                   linkedin_page=lambda client, url: pages.append(url) or {"description": "Python and Django. " * 5})
    assert pages == ["https://example.com/linkedin"]  # asked Sift what it knows, fetched only the new page
    assert worker.RemoteSink(sift).known(["https://example.com/linkedin", "https://example.com/x"]) == \
        {"https://example.com/linkedin"}
    assert res["added"] == 2
    jobs = store.get_jobs(con, ["https://example.com/linkedin", "https://example.com/indeed"])
    assert jobs["https://example.com/linkedin"]["skills"]  # derived on the server
    last = store.last_scan(con)
    assert last["finished"] and last["added"] == 2
    assert store.get_kv(con, "scan_requested") is None
    assert sift.call("GET", "/config")["scan"] is False  # request consumed


def test_abandoned_laptop_scan_is_dropped_when_the_worker_checks_in(client, con):
    laptop_mode(con)
    con.execute("INSERT INTO scans (started) VALUES (?)", (store.now(),))
    con.commit()
    FakeSift(client).call("GET", "/config")
    assert store.last_scan(con) is None


def test_laptop_fills_descriptions(client, con):
    laptop_mode(con)
    url = "https://www.linkedin.com/jobs/view/42"
    store.upsert(con, make_jobs({"job_url": url, "description": None, "title": "Junior Engineer"}))
    res = worker.do_descriptions(FakeSift(client), {"pause": 0}, sleep=lambda s: None,
                                 fetch=lambda u: "We build services in Python and Django. " * 3)
    assert res == {"tried": 1, "filled": 1, "blocked": False}
    assert descriptions.pending(con, 10) == []


def test_bad_uploads_are_refused_or_cleaned(client, con):
    laptop_mode(con)
    sid = client.post("/api/worker/scan/start", headers=AUTH).json()["scan_id"]
    assert client.post(f"/api/worker/scan/{sid}/jobs", headers=AUTH, json={"jobs": "nope"}).status_code == 400
    r = client.post(f"/api/worker/scan/{sid}/jobs", headers=AUTH,
                    json={"jobs": [{"job_url": "javascript:alert(1)", "title": "x"},
                                   {"job_url": "https://ok.example/1", "title": "T" * 5000, "company": "Acme",
                                    "search_city": "Pune", "evil": "ignored"}]})
    assert r.json() == {"added": 1}
    assert len(store.get_jobs(con, ["https://ok.example/1"])["https://ok.example/1"]["title"]) == 1000


def test_scan_now_in_laptop_mode_asks_the_laptop(client, con):
    laptop_mode(con)
    client.post("/login", data={"username": "admin", "password": "test-pass"})
    r = client.post("/scan/run", follow_redirects=False)
    assert r.status_code == 303 and "laptop" in r.headers["location"]
    assert store.get_kv(con, "scan_requested")
