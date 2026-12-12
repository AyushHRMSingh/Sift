import pandas as pd

from jobfinder import descriptions, matching, store
from jobfinder.scan import run_scan
from tests.conftest import make_jobs


def _scan(search, **kw):
    sleeps = []
    res = run_scan(["python developer"], ["Pune"], ["linkedin", "indeed"], full=False, pause=0, retries=2,
                   retry_wait=600, sleep=sleeps.append, search=search, **kw)
    return res, sleeps


def test_blocked_board_is_retried_alone_after_a_wait(con):
    calls = []

    def search(term, city, boards, *a):
        calls.append(list(boards))
        if boards == ["linkedin"] and calls.count(["linkedin"]) == 1:
            return pd.DataFrame(), {"linkedin": "response status code 429"}
        return make_jobs({"site": boards[0], "title": f"Python Dev {len(calls)}", "job_url": f"https://example.com/{len(calls)}"}), {}

    res, sleeps = _scan(search)
    assert calls == [["indeed"], ["linkedin"], ["linkedin"]]  # passed on the quick retry
    assert 600 not in sleeps and any(30 <= s <= 60 for s in sleeps)
    assert res["errors"] == [] and res["added"] == 2


def test_board_still_blocked_after_all_retries_is_reported(con):
    res, sleeps = _scan(lambda *a: (pd.DataFrame(), {"linkedin": "429"}))
    assert sleeps.count(600) == 2
    assert res["errors"] == ["python developer · Pune · linkedin: 429"]


def test_crashing_search_does_not_abort_and_is_retried(con):
    calls = []

    def search(term, city, boards, *a):
        calls.append(list(boards))
        if len(calls) == 1:
            raise RuntimeError("boom")
        return make_jobs({"site": boards[0], "title": f"Python Dev {len(calls)}", "job_url": f"https://example.com/{len(calls)}"}), {}

    res, _ = _scan(search)
    assert calls == [["indeed"], ["linkedin"], ["indeed"]]  # only the crashed board is retried
    assert res["errors"] == [] and res["added"] == 2


def _blank_linkedin_job(con, url="https://www.linkedin.com/jobs/view/123"):
    store.upsert(con, make_jobs({"job_url": url, "description": None, "title": "Junior Engineer"}))
    return url


def test_refetch_fills_description_and_recomputes_skills(con):
    url = _blank_linkedin_job(con)
    res = descriptions.refetch(con, fetch=lambda u: "We build services in Python and Django. " * 3, sleep=lambda s: None)
    assert res == {"tried": 1, "filled": 1, "blocked": False}
    assert "Python" in store.get_jobs(con, [url])[url]["skills"]
    assert descriptions.pending(con, 10) == []


def test_refetch_stops_at_block_without_spending_a_try(con):
    url = _blank_linkedin_job(con)

    def blocked(u):
        raise descriptions.Blocked("status 429")

    assert descriptions.refetch(con, fetch=blocked, sleep=lambda s: None)["blocked"]
    assert descriptions.pending(con, 10) == [url]


def test_job_without_description_waits_off_queue_until_tries_run_out(con):
    url = _blank_linkedin_job(con)
    queue = lambda: matching.ranked(store.load(con, "new", description=False), matching.Profile(con))["job_url"].tolist()
    assert url not in queue()
    for _ in range(descriptions.MAX_TRIES):
        descriptions.refetch(con, fetch=lambda u: None, sleep=lambda s: None)
    assert url in queue() and descriptions.pending(con, 10) == []


def test_live_proxies_drops_offline_ones_and_keeps_direct():
    from jobfinder import proxies
    up = {("127.0.0.1", 8881)}
    check = lambda addr, timeout: addr in up
    assert proxies.live([], check=check) is None
    assert proxies.live(["localhost", "127.0.0.1:8881", "u:p@127.0.0.1:8882"], check=check) == ["localhost", "127.0.0.1:8881"]
    assert proxies.live(["http://127.0.0.1:8882"], check=check) is None  # all down: go direct
    assert proxies._addr("http://user:pa:ss@host.example:3128") == ("host.example", 3128)


def test_linkedin_searches_never_fetch_job_pages_but_other_boards_do():
    from jobfinder.scan import _search
    calls = []

    def scrape(group, term, city, n, days, fetch, region, proxies):
        calls.append((group, fetch))
        return make_jobs({"site": group[0]}), ({"linkedin": "429"} if group == ["linkedin"] else {})

    df, errors = _search("python", "Pune", ["linkedin", "indeed", "naukri"], 30, 7, True, None, scrape=scrape)
    assert calls == [(["indeed", "naukri"], True), (["linkedin"], False)]
    assert sorted(df["site"]) == ["indeed", "linkedin"] and errors == {"linkedin": "429"}


def test_parse_times_cleans_input():
    from jobfinder.web.scheduler import parse_times
    assert parse_times("18:30, 6:00 bogus 25:00 06:00") == ["06:00", "18:30"]
    assert parse_times("") == [] and parse_times(None) == [] and parse_times(["18:00", "6:00"]) == ["06:00", "18:00"]


def test_fixed_times_run_once_per_slot(con):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from jobfinder.web import scheduler
    tz = ZoneInfo("Asia/Kolkata")
    at = lambda d, h, m: datetime(2026, 12, d, h, m, tzinfo=tz)
    store.set_kv(con, "scan_config", {"scan_times": ["06:00", "18:00"]})
    con.execute("INSERT INTO scans (started, finished) VALUES (?, ?)", (at(9, 6, 0).isoformat(), at(9, 6, 40).isoformat()))
    con.commit()
    assert not scheduler.due(con, at(9, 12, 0))   # 06:00 slot already done
    assert scheduler.due(con, at(9, 18, 1))       # 18:00 passed
    assert not scheduler.due(con, at(9, 18, 45))  # too late for the 18:00 slot: wait for the next one
    assert not scheduler.due(con, at(10, 2, 0))   # missed slots are not caught up


def test_fixed_times_do_not_scan_on_an_empty_history(con):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from jobfinder.web import scheduler
    tz = ZoneInfo("Asia/Kolkata")
    store.set_kv(con, "scan_config", {"scan_times": ["18:00"]})
    assert not scheduler.due(con, datetime(2026, 12, 9, 15, 40, tzinfo=tz))  # after a wipe or restart: wait
    assert scheduler.due(con, datetime(2026, 12, 9, 18, 5, tzinfo=tz))


def test_linkedin_job_without_description_shows_after_wait_hours(con):
    url = _blank_linkedin_job(con)
    old = (pd.Timestamp.now("UTC") - pd.Timedelta(hours=descriptions.WAIT_HOURS + 1)).isoformat()
    con.execute("UPDATE jobs SET first_seen=? WHERE job_url=?", (old, url))
    con.commit()
    queue = matching.ranked(store.load(con, "new", description=False), matching.Profile(con))["job_url"].tolist()
    assert url in queue and descriptions.pending(con, 10) == [url]  # shown, and still being fetched


def test_refetch_round_never_overlaps_a_scan(con, monkeypatch):
    from jobfinder.web import scheduler
    _blank_linkedin_job(con)
    store.set_kv(con, "scan_config", {"sites": ["linkedin"]})
    monkeypatch.setattr(scheduler, "refetch", lambda c, **kw: {"tried": 1, "filled": 1, "blocked": False})
    scheduler._lock.acquire()
    try:
        assert scheduler.refetch_round() is None          # a scan holds the lock: skip this round
    finally:
        scheduler._lock.release()
    assert scheduler.refetch_round() == {"tried": 1, "filled": 1, "blocked": False}
    assert not scheduler.state["running"]


def test_scan_itself_no_longer_fetches_descriptions(con):
    res, _ = _scan(lambda *a: (make_jobs({}), {}))
    assert "descriptions" not in res


def test_linkedin_result_pages_follow_the_scan_pause():
    from jobspy.linkedin import LinkedIn
    from jobfinder.scan import pace_linkedin
    pace_linkedin(60)
    assert LinkedIn.delay == (30.0, 90.0)
    pace_linkedin(0)
    assert LinkedIn.delay == (3.0, 7.0)  # never faster than JobSpy's own pacing


def test_linkedin_ip_that_gets_blocked_rests_for_the_round(con, monkeypatch):
    import jobfinder.scan as scan
    monkeypatch.setattr(scan, "live_proxies", lambda: ["localhost", "127.0.0.1:8881"])
    used = []

    def search(term, city, boards, n, days, full, region, proxies):
        if boards == ["linkedin"]:
            used.append(proxies[0])
            if proxies == ["localhost"]:
                return pd.DataFrame(), {"linkedin": "429"}
        return make_jobs({"job_url": f"https://example.com/{term}{city}{len(used)}"}), {}

    run_scan(["a", "b", "c", "d"], ["Pune"], ["linkedin"], full=False, pause=0, retries=0, sleep=lambda s: None,
             search=search)
    # localhost: first try + 2 quick retries, then rested; the work IP takes the rest
    assert used == ["localhost"] * 3 + ["127.0.0.1:8881"] * 3


def test_linkedin_skipped_once_every_ip_is_blocked(con):
    asked = []

    def search(term, city, boards, *a):
        if boards == ["linkedin"]:
            asked.append(term)
            return pd.DataFrame(), {"linkedin": "429"}
        return pd.DataFrame(), {}

    res = run_scan(["a", "b", "c"], ["Pune"], ["linkedin", "indeed"], full=False, pause=0, retries=0,
                   sleep=lambda s: None, search=search)
    assert asked == ["a"] * 3  # no proxies: one direct IP; 2 quick retries, then left alone
    assert sum("skipped" in m for m in res["errors"]) == 2


def test_board_blocked_through_quick_retries_waits_for_the_next_round(con):
    calls = []

    def search(term, city, boards, *a, **kw):
        calls.append(list(boards))
        if boards == ["linkedin"] and calls.count(["linkedin"]) <= 3:
            return pd.DataFrame(), {"linkedin": "429"}
        return make_jobs({"site": boards[0], "title": f"Python Dev {len(calls)}",
                          "job_url": f"https://example.com/{len(calls)}"}), {}

    res, sleeps = _scan(search)
    assert calls.count(["linkedin"]) == 4 and 600 in sleeps and res["errors"] == []
