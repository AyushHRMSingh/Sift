import pandas as pd
import pytest
import requests

from jobfinder import linkedin, store
from jobfinder.scan import linkedin_jobs, run_scan


class Resp:
    def __init__(self, status=200, text="", url=linkedin.SEARCH):
        self.status_code, self.text, self.url = status, text, url


class FakeSession:
    """Answers from a script: each item is a status, a (status, text) pair, a Resp or an exception."""

    def __init__(self, *script):
        self.script, self.calls, self.headers, self.proxies = list(script), [], {}, {}
        self.cookies = requests.cookies.RequestsCookieJar()
        self.cookies.set("bcookie", "x")

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        step = self.script.pop(0) if self.script else 200
        if isinstance(step, Exception):
            raise step
        if isinstance(step, Resp):
            return step
        status, text = step if isinstance(step, tuple) else (step, "")
        return Resp(status, text, url)


def client(*script, proxy=None):
    sleeps = []
    c = linkedin.Client(proxy, session=FakeSession(*script), sleep=sleeps.append, clock=lambda: 0.0)
    return c, sleeps


def card(i, title="Python Developer", place="Pune, Maharashtra, India", pay=""):
    pay = f'<span class="job-search-card__salary-info">{pay}</span>' if pay else ""
    return (f'<div class="base-search-card" data-entity-urn="urn:li:jobPosting:{i}">'
            f'<h3 class="base-search-card__title"> {title} </h3><h4 class="base-search-card__subtitle">Acme</h4>'
            f'<span class="job-search-card__location">{place}</span><time datetime="2026-12-11"></time>{pay}</div>')


def page(*ids, **kw):
    return "".join(card(i, **kw) for i in ids)


POSTING = """<div class="show-more-less-html__markup foo"><p>We build services in <b>Python</b> and Django.</p></div>
<div class="compensation__salary">₹6,00,000.00/yr - ₹9,00,000.00/yr</div>
<h3 class="description__job-criteria-subheader">Seniority level</h3><span class="description__job-criteria-text">Entry level</span>
<h3 class="description__job-criteria-subheader">Employment type</h3><span class="description__job-criteria-text">Full-time</span>"""


# ---------------------------------------------------------------- the client
def test_429_is_retried_after_a_few_seconds_and_pace_recovers():
    c, sleeps = client(429, 429, (200, "ok"))
    assert c.get(linkedin.SEARCH).text == "ok"
    assert [round(s) for s in sleeps if s >= 3] == [3, 4] or all(3 <= s <= 6 for s in sleeps if s >= 3)
    assert c.stats == {"refused": 2, "ok": 1}
    assert c.gap == linkedin.GAP  # two refusals are noise: no slow-down, and a success resets anyway


def test_only_a_streak_of_refusals_slows_the_pace():
    c, _ = client(429, (200, "ok"), 429, (200, "ok"), 429, 429, 429, 429)
    c.get(linkedin.SEARCH), c.get(linkedin.SEARCH)
    assert c.gap == linkedin.GAP  # alternating refusals: LinkedIn's usual noise
    c.session.script.append((200, "ok"))
    gaps = []
    orig = c.sleep
    c.sleep = lambda s: (gaps.append(c.gap), orig(s))
    c.get(linkedin.SEARCH)
    assert max(gaps) > linkedin.GAP and c.gap == linkedin.GAP  # slowed during the streak, reset after


def test_ip_counts_as_blocked_only_after_minutes_of_refusals():
    c, sleeps = client(*[429] * 20)
    with pytest.raises(linkedin.Blocked, match="9 times in a row"):
        c.get(linkedin.SEARCH)
    assert sum(sleeps) >= sum(linkedin.RETRY_WAITS)  # ~8 minutes of rest before giving up
    assert c.gap > linkedin.GAP * 5  # much slower by then


def test_missing_job_is_none_not_a_refusal():
    c, _ = client(404)
    assert c.get(linkedin.POSTING.format(1)) is None and c.stats["refused"] == 0


def test_dead_proxy_gives_up_at_once_but_direct_network_blip_is_retried():
    c, _ = client(requests.ConnectionError("refused"), proxy="127.0.0.1:8881")
    with pytest.raises(linkedin.Blocked, match="connection failed"):
        c.get(linkedin.SEARCH)
    c, _ = client(requests.ConnectionError("wifi"), (200, "ok"))
    assert c.get(linkedin.SEARCH).text == "ok"


def test_login_wall_counts_as_refusal_and_starts_a_fresh_session():
    c, _ = client(Resp(200, "login", "https://www.linkedin.com/authwall?x"), (200, "ok"))
    assert c.get(linkedin.SEARCH).text == "ok"
    assert c.stats["refused"] == 1 and not c.session.cookies


def test_cookies_are_kept_between_requests():
    c, _ = client(200, 200)
    c.get(linkedin.SEARCH), c.get(linkedin.SEARCH)
    assert c.session.cookies.get("bcookie") == "x"


def test_requests_on_one_ip_are_spaced():
    now = [0.0]
    sleeps = []
    c = linkedin.Client(session=FakeSession(), sleep=lambda s: (sleeps.append(s), now.__setitem__(0, now[0] + s)),
                        clock=lambda: now[0])
    for _ in range(3):
        c.get(linkedin.SEARCH)
    assert len(sleeps) == 2 and all(linkedin.GAP * 0.8 <= s <= linkedin.GAP * 1.2 for s in sleeps)


# ---------------------------------------------------------------- parsing
def test_parse_pay_handles_indian_grouping_and_intervals():
    assert linkedin.parse_pay("₹6,00,000.00/yr - ₹8,00,000.00/yr") == {
        "min_amount": 600000.0, "max_amount": 800000.0, "currency": "INR", "interval": "yearly"}
    assert linkedin.parse_pay("$40.00/hr - $55.00/hr")["interval"] == "hourly"
    assert linkedin.parse_pay("Competitive") == {} and linkedin.parse_pay(None) == {}


def test_parse_cards_and_posting():
    cards = linkedin.parse_cards(page(11, 12, pay="₹6,00,000.00/yr - ₹8,00,000.00/yr") + '<div class="base-search-card"></div>')
    assert [c["id"] for c in cards] == ["11", "12"]
    assert cards[0] | {"min_amount": None} == {
        "id": "11", "job_url": "https://www.linkedin.com/jobs/view/11", "site": "linkedin", "title": "Python Developer",
        "company": "Acme", "location": "Pune, Maharashtra, India", "date_posted": "2026-12-11", "reposted": None, "min_amount": None,
        "max_amount": 800000.0, "currency": "INR", "interval": "yearly"}
    p = linkedin.parse_posting(POSTING)
    assert "**Python**" in p["description"] and "foo" not in p["description"]
    assert (p["job_type"], p["job_level"], p["min_amount"]) == ("fulltime", "entry level", 600000.0)


# ---------------------------------------------------------------- search
def test_search_pages_until_a_short_page_and_asks_for_the_lookback():
    c, _ = client((200, page(*range(10))), (200, page(*range(10, 13))))
    jobs = linkedin.search(c, "python", "Pune, India", 48, 30)
    assert len(jobs) == 13
    assert [p["start"] for _, p in c.session.calls] == [0, 10] and c.session.calls[0][1]["f_TPR"] == "r172800"


def test_search_that_runs_out_of_patience_keeps_what_it_got():
    c, _ = client((200, page(*range(10))), *[429] * 9)
    with pytest.raises(linkedin.Blocked) as e:
        linkedin.search(c, "python", "Pune, India", 24, 30)
    assert len(e.value.partial) == 10


def test_job_pages_only_for_relevant_jobs_not_already_described(con):
    c, _ = client((200, page(1, 2) + card(3, place="Delhi, India") + card(4, title="Senior Staff Architect")),
                  (200, POSTING))
    df, done, blocked = linkedin_jobs(c, "python developer", "Pune", 30, 7, _region(),
                                      known=lambda urls: {"https://www.linkedin.com/jobs/view/1"})
    assert done and blocked is None
    assert [u for u, _ in c.session.calls] == [linkedin.SEARCH, linkedin.POSTING.format(2)]  # 3, 4 filtered; 1 known
    got = df.set_index("job_url")
    assert pd.isna(got.loc["https://www.linkedin.com/jobs/view/1", "description"]) if "description" in got else True
    assert "Python" in got.loc["https://www.linkedin.com/jobs/view/2", "description"]
    assert got.loc["https://www.linkedin.com/jobs/view/2", "job_type"] == "fulltime"


def _region():
    from jobfinder import packs
    return packs.active().region


# ---------------------------------------------------------------- scan: several IPs
class FakeClient:
    def __init__(self, ip):
        self.ip, self.name = ip, ip or "direct"


def test_ips_share_the_searches_and_a_refused_ip_hands_its_search_on(con, monkeypatch):
    import jobfinder.scan as scan
    monkeypatch.setattr(scan, "live_proxies", lambda: ["localhost", "127.0.0.1:8881"])
    done_by = {}

    def fetch(client, term, city, n, days, region, details, known):
        if client.ip == "localhost" and term == "b":
            return pd.DataFrame(), False, linkedin.Blocked("429, 9 times in a row")
        done_by[term] = client.ip
        return pd.DataFrame([{"job_url": f"https://www.linkedin.com/jobs/view/{ord(term)}", "title": f"Python Developer {term}",
                              "location": "Pune", "site": "linkedin"}]), True, None

    res = run_scan(list("abcdef"), ["Pune"], ["linkedin"], full=False, retries=0, sleep=lambda s: None,
                   linkedin_client=FakeClient, linkedin_fetch=fetch)
    assert sorted(done_by) == list("abcdef") and done_by["b"] == "127.0.0.1:8881"
    assert res["errors"] == [] and res["added"] == 6


def test_searches_every_ip_refused_wait_for_the_next_round(con):
    calls = []

    def fetch(client, term, city, *a):
        calls.append(term)
        if len(calls) == 1:
            return pd.DataFrame(), False, linkedin.Blocked("429, 9 times in a row")
        return pd.DataFrame(), True, None

    sleeps = []
    res = run_scan(["a", "b"], ["Pune"], ["linkedin"], full=False, retries=1, retry_wait=600, sleep=sleeps.append,
                   linkedin_client=FakeClient, linkedin_fetch=fetch)
    assert calls[0] == "a" and sorted(calls[1:]) == ["a", "b"] and 600 in sleeps and res["errors"] == []


def test_a_search_still_refused_after_all_rounds_is_reported(con):
    def fetch(*a):
        return pd.DataFrame(), False, linkedin.Blocked("429, 9 times in a row")

    res = run_scan(["a"], ["Pune"], ["linkedin"], full=False, retries=1, retry_wait=1, sleep=lambda s: None,
                   linkedin_client=FakeClient, linkedin_fetch=fetch)
    assert res["errors"] == ["a · Pune · linkedin: LinkedIn kept refusing: 429, 9 times in a row"]


def test_partial_results_are_kept_when_an_ip_gives_out_mid_search(con):
    first = []

    def fetch(client, term, city, *a):
        if not first:
            first.append(1)
            return pd.DataFrame([{"job_url": "https://www.linkedin.com/jobs/view/7", "title": "Python Developer",
                                  "location": "Pune", "site": "linkedin"}]), False, linkedin.Blocked("x")
        return pd.DataFrame(), True, None

    res = run_scan(["a"], ["Pune"], ["linkedin"], full=False, retries=1, retry_wait=1, sleep=lambda s: None,
                   linkedin_client=FakeClient, linkedin_fetch=fetch)
    assert res["added"] == 1 and res["errors"] == []
    assert store.get_jobs(con, ["https://www.linkedin.com/jobs/view/7"])


def _one_job(client, term, city, n, days, region, details, known):
    assert details is False  # the scan fetches job pages itself, after every search
    return pd.DataFrame([{"job_url": f"https://www.linkedin.com/jobs/view/{ord(term)}", "title": f"Python Developer {term}",
                          "location": "Pune", "site": "linkedin", "applicants": None}]), True, None


def test_job_pages_come_after_all_searches_and_only_when_descriptions_are_on(con):
    order = []

    def fetch(*a):
        order.append("search")
        return _one_job(*a)

    def page(client, url):
        order.append("page")
        return {"description": "We build services in Python and Django. " * 3, "applicants": 12, "apply_mode": "easy"}

    run_scan(["a", "b"], ["Pune"], ["linkedin"], full=True, retries=0, linkedin_client=FakeClient,
             linkedin_fetch=fetch, linkedin_page=page)
    assert order == ["search", "search", "page", "page"]
    job = store.get_job(con, "https://www.linkedin.com/jobs/view/97")
    assert "Python" in job["skills"] and job["applicants"] == 12 and job["apply_mode"] == "easy"
    order.clear()
    run_scan(["c"], ["Pune"], ["linkedin"], full=True, retries=0, linkedin_client=FakeClient, linkedin_fetch=fetch,
             linkedin_page=page, linkedin_details=False)
    run_scan(["d"], ["Pune"], ["linkedin"], full=False, retries=0, linkedin_client=FakeClient, linkedin_fetch=fetch,
             linkedin_page=page)
    assert order == ["search", "search"]


def test_known_jobs_and_refused_pages_are_not_retried_as_searches(con):
    pages = []

    def page(client, url):
        pages.append(url)
        raise linkedin.Blocked("429, 9 times in a row")

    store.upsert(con, pd.DataFrame([{"job_url": "https://www.linkedin.com/jobs/view/97", "title": "Python Developer a",
                                     "location": "Pune", "site": "linkedin", "search_city": "Pune",
                                     "description": "We build services in Python and Django. " * 3}]))
    res = run_scan(["a", "b"], ["Pune"], ["linkedin"], full=True, retries=0, linkedin_client=FakeClient,
                   linkedin_fetch=_one_job, linkedin_page=page)
    assert pages == ["https://www.linkedin.com/jobs/view/98"]  # job 97 is already described
    assert res["errors"] == []  # descriptions left to the refetch loop, not counted against the scan


def test_described_lists_jobs_that_need_no_page(con):
    from tests.conftest import make_jobs
    store.upsert(con, make_jobs({"job_url": "https://a/1"}, {"job_url": "https://a/2", "description": None,
                                                              "title": "Other"}))
    assert store.described(con, ["https://a/1", "https://a/2", "https://a/3"]) == {"https://a/1"}
