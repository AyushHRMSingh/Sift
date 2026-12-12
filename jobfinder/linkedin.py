"""LinkedIn's public (guest) job search and job pages, fetched patiently.

What we measured (Dec 2026, home CGNAT IPv4, see the commit message for the runs): LinkedIn answers about a third
of guest requests with 429 however slowly we go, and the very same request passes 3-7 seconds later. A 429 is a coin
toss, not a ban. So a refused request is retried after a few seconds, the pace slows a little after each refusal and
recovers after each success, and an IP only counts as blocked once it has refused for minutes on end.
Cookies are kept between requests: starting every request fresh (JobSpy's way) drew noticeably more 429s.
"""
import logging
import random
import re
import time
from collections import Counter
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup
from markdownify import markdownify

log = logging.getLogger("jobfinder.linkedin")

BASE = "https://www.linkedin.com"
SEARCH = BASE + "/jobs-guest/jobs/api/seeMoreJobPostings/search"
POSTING = BASE + "/jobs-guest/jobs/api/jobPosting/{}"
HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,"
              "application/signed-exchange;v=b3;q=0.7",
    "accept-language": "en-US,en;q=0.9",
    "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/120.0.0.0 Safari/537.36",
}
PER_PAGE = 10
MAX_START = 1000  # LinkedIn serves at most ~1000 results per search

GAP = 2.5        # seconds between requests on one IP, +-20%
MAX_GAP = 20.0   # after 3+ refusals in a row the gap grows 50% per refusal, up to this; any success resets it
STREAK = 3       # single refusals are LinkedIn's background noise (~1 in 3 whatever the pace): only a streak slows us
# Wait after the 1st, 2nd, ... refusal in a row. A 429 nearly always clears within seconds, so the first waits are
# short; the long tail gives a genuinely throttled IP ~8 minutes of rest before we give up on it.
RETRY_WAITS = (3, 4, 6, 15, 30, 60, 120, 240)


class Blocked(Exception):
    """This IP keeps refusing, or its proxy is unreachable. `partial` holds whatever was fetched before."""

    def __init__(self, message: str, partial=None):
        super().__init__(message)
        self.partial = partial if partial is not None else []


def _proxy(proxy: str | None) -> dict | None:
    if not proxy or proxy in ("localhost", "http://localhost"):
        return None
    url = proxy if re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*://", proxy) else f"http://{proxy}"
    return {"http": url, "https": url}


class Client:
    """One IP's connection to LinkedIn: paced, patient, cookies kept. Not thread-safe: one thread per client."""

    def __init__(self, proxy: str | None = None, gap: float = GAP, max_gap: float = MAX_GAP,
                 waits=RETRY_WAITS, sleep=time.sleep, clock=time.monotonic, session=None):
        self.proxy = proxy
        self.name = "direct" if _proxy(proxy) is None else proxy.rsplit("@", 1)[-1]
        self.session = session or requests.Session()
        self.session.headers.update(HEADERS)
        if _proxy(proxy):
            self.session.proxies = _proxy(proxy)
        self.base_gap = self.gap = gap
        self.max_gap, self.waits, self.sleep, self.clock = max_gap, waits, sleep, clock
        self.last: float | None = None
        self.streak = 0  # refusals in a row, across requests
        self.stats = Counter()

    def _wait_turn(self) -> None:
        if self.last is not None:
            left = self.last + self.gap * random.uniform(0.8, 1.2) - self.clock()
            if left > 0:
                self.sleep(left)

    def get(self, url: str, params: dict | None = None) -> requests.Response | None:
        """The page (status 200), or None if it doesn't exist. Raises Blocked when this IP won't answer."""
        for refusals in range(len(self.waits) + 1):
            self._wait_turn()
            try:
                r = self.session.get(url, params=params, timeout=20)
            except (requests.exceptions.ProxyError, requests.exceptions.SSLError) as e:
                raise Blocked(f"proxy failed: {e}") from e
            except requests.ConnectionError as e:
                if self.proxy and _proxy(self.proxy):  # proxy machine went away
                    raise Blocked(f"connection failed: {e}") from e
                r, why = None, f"connection failed: {e}"
            except requests.Timeout:
                r, why = None, "timed out"
            finally:
                self.last = self.clock()
            if r is not None:
                if r.status_code in (404, 410):
                    self.stats["missing"] += 1
                    return None
                walled = not urlparse(r.url).path.startswith(urlparse(url).path)  # bounced to the login wall
                if r.status_code == 200 and not walled:
                    self.stats["ok"] += 1
                    self.streak, self.gap = 0, self.base_gap
                    return r
                why = "redirected to the login wall" if walled else f"status {r.status_code}"
                if walled or r.status_code == 999:
                    self.session.cookies.clear()  # a flagged session: start a fresh one
            self.stats["refused"] += 1
            self.streak += 1
            if self.streak >= STREAK:
                self.gap = min(self.max_gap, self.gap * 1.5)
            if refusals == len(self.waits):
                raise Blocked(f"{why}, {refusals + 1} times in a row")
            self.sleep(self.waits[refusals] * random.uniform(1.0, 1.3))
        raise AssertionError("unreachable")


# ------------------------------------------------------------------ parsing
CURRENCIES = {"₹": "INR", "$": "USD", "CA$": "CAD", "A$": "AUD", "£": "GBP", "€": "EUR"}
INTERVALS = {"/yr": "yearly", "/mo": "monthly", "/wk": "weekly", "/hr": "hourly"}
JOB_TYPES = {"fulltime", "parttime", "contract", "internship", "temporary"}
_PAY = re.compile(r"([^\d\s]+)\s?([\d,]+(?:\.\d+)?)(/\w+)?\s*[-–]\s*[^\d\s]*\s?([\d,]+(?:\.\d+)?)")


def parse_pay(text: str | None) -> dict:
    """"₹6,00,000.00/yr - ₹8,00,000.00/yr" -> min/max/currency/interval; {} when there's no range."""
    m = _PAY.search(" ".join((text or "").split()))
    if not m:
        return {}
    sym, lo, interval, hi = m.groups()
    return {"min_amount": float(lo.replace(",", "")), "max_amount": float(hi.replace(",", "")),
            "currency": CURRENCIES.get(sym, sym), "interval": INTERVALS.get(interval or "")}


def _text(tag) -> str | None:
    return tag.get_text(" ", strip=True) if tag else None


def parse_cards(html: str) -> list[dict]:
    """Job cards of one search results page."""
    out = []
    for card in BeautifulSoup(html, "html.parser").find_all(class_="base-search-card"):
        job_id = str(card.get("data-entity-urn", "")).rsplit(":", 1)[-1]
        title = _text(card.find("h3", class_="base-search-card__title"))
        if not job_id.isdigit() or not title:
            continue
        posted = card.find("time")
        out.append({
            "id": job_id, "job_url": f"{BASE}/jobs/view/{job_id}", "site": "linkedin", "title": title,
            "company": _text(card.find("h4", class_="base-search-card__subtitle")),
            "location": _text(card.find("span", class_="job-search-card__location")),
            "date_posted": posted.get("datetime") if posted else None,
            "reposted": 1 if posted and "reposted" in posted.get_text().lower() else None,
            **parse_pay(_text(card.find(class_="job-search-card__salary-info"))),
        })
    return out


def _criteria(soup, heading: str) -> str | None:
    for h3 in soup.find_all("h3", class_="description__job-criteria-subheader"):
        if heading in h3.get_text():
            return _text(h3.find_next_sibling("span", class_="description__job-criteria-text"))
    return None


def parse_applicants(text: str | None) -> int | None:
    """"56 applicants" -> 56; "Be among the first 25 applicants" -> 0 (fewer than 25); "Over 200 applicants" -> 201."""
    t = (text or "").lower()
    m = re.search(r"(\d[\d,]*)", t)
    if not m:
        return None
    n = int(m[1].replace(",", ""))
    return 0 if "first" in t else n + 1 if "over" in t else n


def apply_mode(soup) -> str | None:
    """"easy" when you apply on LinkedIn itself, "offsite" when the button leads to the company's own site."""
    names = " ".join(str(t.get("data-tracking-control-name", "")) for t in soup.find_all(attrs={"data-tracking-control-name": True}))
    if "apply-link-onsite" in names:
        return "easy"
    if "apply-link-offsite" in names:
        return "offsite"
    return None


def parse_posting(html: str) -> dict:
    """Description (markdown), pay, employment type, seniority, applicant count, apply mode and repost flag
    from a job page."""
    soup = BeautifulSoup(html, "html.parser")
    posted = _text(soup.find(class_="posted-time-ago__text")) or ""
    div = soup.find("div", class_="show-more-less-html__markup")
    desc = None
    if div:
        div.attrs.clear()
        desc = markdownify(str(div)).strip() or None
    kind = (_criteria(soup, "Employment type") or "").lower().replace("-", "").replace(" ", "")
    level = _criteria(soup, "Seniority level")
    return {"description": desc, "job_type": kind if kind in JOB_TYPES else None,
            "job_level": level.lower() if level else None,
            "applicants": parse_applicants(_text(soup.find(class_=["num-applicants__caption", "num-applicants__figure"]))),
            "apply_mode": apply_mode(soup), "reposted": 1 if "reposted" in posted.lower() else 0,
            **parse_pay(_text(soup.find("div", class_="compensation__salary")))}


# ------------------------------------------------------------------ fetching
def search(client: Client, term: str, location: str, hours: float | None, n: int) -> list[dict]:
    """Up to `n` jobs for one search, newest LinkedIn ordering. Raises Blocked with the jobs fetched so far."""
    params = {"keywords": term, "location": location}
    if hours:
        params["f_TPR"] = f"r{max(3600, int(hours * 3600))}"
    jobs, seen = [], set()
    for start in range(0, MAX_START, PER_PAGE):
        try:
            r = client.get(SEARCH, {**params, "start": start})
        except Blocked as e:
            raise Blocked(str(e), jobs) from e
        cards = parse_cards(r.text) if r is not None else []
        new = [c for c in cards if c["id"] not in seen]
        seen.update(c["id"] for c in new)
        jobs += new
        if len(jobs) >= n or len(cards) < PER_PAGE or not new:
            break
    return jobs[:n]


JOB_ID = re.compile(r"linkedin\.com/jobs/view/(\d+)")


def posting(client: Client, job: str) -> dict | None:
    """A job's page details by id or job URL; None if the job is gone. Raises Blocked."""
    m = JOB_ID.search(job)
    job_id = m[1] if m else job
    if not job_id.isdigit():
        return None
    r = client.get(POSTING.format(job_id))
    return parse_posting(r.text) if r is not None else None
