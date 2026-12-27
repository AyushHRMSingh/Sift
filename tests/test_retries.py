"""Retry waits inside a scan, Stop, board health alerts, and the same for the laptop worker."""
import threading
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from jobfinder import health, scan, settings, store
from jobfinder.scan import run_scan
from jobfinder.sinks import discord
from jobfinder.web import scheduler
from jobfinder.web.app import app
from tests.conftest import make_jobs

LOGIN = {"username": "admin", "password": "test-pass"}


@pytest.fixture
def alerts_sent(monkeypatch):
    sent = []
    monkeypatch.setattr(settings, "DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/1/abc")
    monkeypatch.setattr(settings, "PUBLIC_URL", "https://jobs.example.com")
    monkeypatch.setattr(discord, "_post", lambda url, body: sent.append(body["content"]))
    return sent


def refused_naukri(term, city, boards, *a):
    """Naukri refuses; Indeed, when asked, returns one job."""
    jobs = make_jobs({"site": "indeed", "title": "Python Dev", "job_url": f"https://example.com/{term}"}) \
        if "indeed" in boards else pd.DataFrame()
    return jobs, {"naukri": "429"} if "naukri" in boards else {}


# ------------------------------------------------------------------ retry waits and Stop
def test_server_scan_waits_out_a_refusal_then_retries_and_records_health(con, monkeypatch):
    store.set_kv(con, "scan_config", {"queries": ["python developer"], "cities": ["Pune"], "sites": ["naukri", "indeed"],
                                      "retries": 1, "retry_wait_minutes": 0.001})
    calls = []

    def search(term, city, boards, *a):
        calls.append(list(boards))
        return refused_naukri(term, city, boards)
    monkeypatch.setattr(scheduler, "run_scan", lambda *a, **k: run_scan(*a, **k, search=search))
    assert scheduler.run_now()
    assert calls == [["naukri", "indeed"], ["naukri"]]  # the wait passed, then only the refused board
    assert not scheduler._lock.locked() and not scheduler.state["running"]
    assert store.last_scan(con)["errors"] == "python developer · Pune · naukri: 429"
    assert store.get_kv(con, "board_history")["indeed"] == [[1, 1]]


def test_stop_cuts_a_retry_wait_short(con):
    stop = threading.Event()
    calls, waits, said = [], [], []

    def sleep(s):
        waits.append(s)
        if len(waits) == 2:
            stop.set()  # pressed Stop two minutes into the 30-minute wait

    res = run_scan(["a"], ["Pune"], ["naukri", "indeed"], full=False, pause=0, retries=2, retry_wait=1800,
                   sleep=sleep, search=lambda t, c, b, *a: calls.append(b) or refused_naukri(t, c, b),
                   progress=lambda m, f: said.append(m), stop=stop)
    assert calls == [["naukri", "indeed"]] and waits == [60, 60]  # no retry round after Stop
    assert res["stopped"] and res["failed"] == {}
    assert "1 searches refused (round 1/2); retrying in 30 min" in said and any("in 29 min" in m for m in said)


def test_stop_ends_a_scan_after_the_search_in_hand(con):
    stop = threading.Event()
    calls = []

    def search(term, city, boards, *a):
        calls.append(term)
        stop.set()  # pressed Stop during the first search
        return refused_naukri(term, city, boards)

    res = run_scan(["a", "b", "c"], ["Pune"], ["naukri", "indeed"], full=False, pause=0, sleep=lambda s: None,
                   search=search, stop=stop)
    assert calls == ["a"] and res["stopped"] and res["failed"] == {}
    assert any("Stopped" in e for e in res["errors"])


def test_stop_reaches_the_linkedin_threads(con):
    stop = threading.Event()
    calls = []

    class FakeClient:
        def __init__(self, ip):
            self.ip, self.name = ip, "direct"

    def fetch(client, term, *a):
        calls.append(term)
        stop.set()
        return pd.DataFrame(), True, None

    res = run_scan(list("abcd"), ["Pune"], ["linkedin"], full=False, sleep=lambda s: None, linkedin_client=FakeClient,
                   linkedin_fetch=fetch, stop=stop)
    assert calls == ["a"] and res["stopped"] and res["errors"] == ["Stopped before the end, as asked; searches not yet run were skipped."]


def test_stop_and_scan_now_routes(con):
    with TestClient(app, base_url="https://testserver") as c:
        c.post("/login", data=LOGIN)
        assert "Nothing%20is%20running" in c.post("/scan/stop", follow_redirects=False).headers["location"]
        scheduler.state["running"] = True
        try:
            assert "already%20running" in c.post("/scan/run", follow_redirects=False).headers["location"]
            assert ">Stop</button>" in c.get("/scan").text
            c.post("/scan/stop")
            assert scheduler.stop_event.is_set()
        finally:
            scheduler.state["running"] = False
            scheduler.stop_event.clear()


# ------------------------------------------------------------------ board health
def _res(boards, failed=None, searches=None):
    return {"boards": boards, "failed": failed or {}, "searches": searches or {b: 3 for b in boards}}


def test_a_board_that_suddenly_returns_nothing_raises_one_alert_then_an_all_clear(con, alerts_sent):
    for _ in range(3):
        health.record(con, _res({"indeed": [20, 15]}), full_scan=True, final=True)
    assert alerts_sent == []
    health.record(con, _res({"indeed": [0, 0]}), full_scan=True, final=True)
    health.record(con, _res({"indeed": [0, 0]}), full_scan=True, final=True)  # still broken: no second message
    assert len(alerts_sent) == 1 and "Indeed returned no jobs" in alerts_sent[0] and "usually brings about 15" in alerts_sent[0]
    assert alerts_sent[0].endswith("https://jobs.example.com/scan")
    assert "empty:indeed" in health.alerts(con)
    health.record(con, _res({"indeed": [12, 9]}), full_scan=True, final=True)
    assert len(alerts_sent) == 2 and "returning jobs again" in alerts_sent[1] and health.alerts(con) == {}


def test_a_board_whose_jobs_all_fail_the_filter_raises_an_alert(con, alerts_sent):
    """How the Indeed "KA, India" locations went unnoticed: jobs came back, the city filter dropped them all."""
    for _ in range(health.FILTERED_RUNS):
        health.record(con, _res({"indeed": [20, 0]}), full_scan=True, final=True)
    assert len(alerts_sent) == 1 and "none passed the city and title filter" in alerts_sent[0]


def test_new_board_with_no_history_and_refused_scans_do_not_count_as_empty(con, alerts_sent):
    health.record(con, _res({"naukri": [0, 0]}), full_scan=True, final=True)
    for _ in range(4):
        health.record(con, _res({"linkedin": [30, 20]}), full_scan=True, final=True)
    # every LinkedIn search refused: no jobs, but that says nothing about LinkedIn's pages
    health.record(con, _res({"linkedin": [0, 0]}, failed={"linkedin": [["a", "Pune"]] * 3}), full_scan=True, final=False)
    assert alerts_sent == []


def test_searches_still_refused_after_every_retry_raise_an_alert(con, alerts_sent):
    failed = {"linkedin": [["a", "Pune"], ["b", "Pune"]]}
    health.record(con, _res({"linkedin": [5, 5]}, failed=failed, searches={"linkedin": 3}), full_scan=True, final=False)
    assert alerts_sent == []  # a retry is coming
    health.record(con, {"boards": {"linkedin": [0, 0]}, "failed": failed}, full_scan=False, final=True,
                  searches={"linkedin": 3})
    assert len(alerts_sent) == 1 and "LinkedIn still refused 2 of 3 searches after every retry" in alerts_sent[0]


def test_a_crashed_scan_is_reported(con, alerts_sent, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("parser broke")
    monkeypatch.setattr(scheduler, "run_scan", boom)
    scheduler.run_now()
    assert "A scan crashed: RuntimeError: parser broke" in alerts_sent[0]
    with TestClient(app, base_url="https://testserver") as c:
        c.post("/login", data=LOGIN)
        assert "parser broke" in c.get("/scan").text
        c.post("/scan/alert/dismiss", data={"key": "crash"})
        assert "parser broke" not in c.get("/scan").text


# ------------------------------------------------------------------ the laptop worker
TOKEN = "t0ken"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def test_laptop_retries_records_health_and_hears_stop(con, monkeypatch):
    from jobfinder import worker
    monkeypatch.setattr(settings, "WORKER_TOKEN", TOKEN)
    store.set_kv(con, "scan_config", {"scanner": "laptop", "queries": ["q"], "cities": ["Pune"],
                                      "sites": ["naukri", "indeed"], "retries": 1, "laptop_retry_wait_minutes": 0.001})
    store.set_kv(con, "scan_requested", store.now())
    with TestClient(app, base_url="https://testserver") as c:
        class Sift(worker.Sift):
            def __init__(self):
                self.url = "https://testserver/api/worker"

            def call(self, method, path, tries=1, **kw):
                r = c.request(method, "/api/worker" + path, headers=AUTH, **kw)
                assert r.status_code == 200, r.text
                return r.json()

        sift = Sift()
        cfg = sift.call("GET", "/config")
        assert cfg["scan"] and cfg["retries"] == 1
        calls = []
        monkeypatch.setattr(scan, "run_scan", lambda *a, **k: run_scan(
            *a, **k, search=lambda t, ci, boards, *x: calls.append(boards) or refused_naukri(t, ci, boards)))
        worker.do_scan(sift, cfg)
        assert calls == [["naukri", "indeed"], ["naukri"]]  # waited on the laptop, retried there
        assert store.last_scan(con)["finished"]
        assert store.get_kv(con, "board_history")["indeed"] == [[1, 1]]  # health recorded for the laptop's scan

        # Stop: the next progress report (at least once a minute) tells the laptop
        sid = sift.call("POST", "/scan/start")["scan_id"]
        assert sift.call("POST", f"/scan/{sid}/progress", json={"message": "x", "progress": 0.1})["stop"] is False
        c.post("/login", data=LOGIN)
        c.post("/scan/stop")
        sink = worker.RemoteSink(sift)
        sink.scan_id = sid
        sink.progress("y", 0.2)
        assert sink.stop.is_set()
        sift.call("POST", "/scan/start")  # the next scan starts with Stop cleared
        sink.progress("z", 0.0)
        assert sift.call("POST", f"/scan/{sid}/progress", json={"message": "x", "progress": 0.1})["stop"] is False
