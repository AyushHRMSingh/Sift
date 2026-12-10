"""Fill in LinkedIn descriptions that a scan couldn't fetch (LinkedIn throttles the per-job pages).
A few jobs per run, slowly, and stop at the first sign of a block so the next run starts fresh."""
import logging
import random
import re
import sqlite3
import time
from typing import Callable
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from . import store

log = logging.getLogger("jobfinder.descriptions")
MAX_TRIES = 3  # after this many failed fetches a job is shown without a description
WAIT_HOURS = 12  # ...and after this long it is shown anyway, while fetching keeps trying
JOB_ID = re.compile(r"linkedin\.com/jobs/view/(\d+)")


class Blocked(Exception):
    pass


def pending(con: sqlite3.Connection, limit: int) -> list[str]:
    """Unswiped LinkedIn jobs still missing a description, newest first."""
    return [r[0] for r in con.execute(
        "SELECT job_url FROM jobs WHERE site='linkedin' AND status='new' "
        f"AND LENGTH(COALESCE(description,'')) <= {store.MIN_DESC} AND COALESCE(desc_tries,0) < ? "
        "ORDER BY first_seen DESC LIMIT ?", (MAX_TRIES, limit))]


def _session(proxies=None):
    from jobspy.linkedin.constant import headers
    from jobspy.util import RequestsRotating
    s = RequestsRotating(proxies, clear_cookies=True)
    s.headers.update(headers)
    return s


def fetch_linkedin(session, url: str) -> str | None:
    """The posting's description as markdown, None if the page has none. Raises Blocked when throttled."""
    from jobspy.model import DescriptionFormat
    from jobspy.util import description_fields
    m = JOB_ID.search(url)
    if not m:
        return None
    import requests
    try:
        r = session.get(f"https://www.linkedin.com/jobs/view/{m[1]}", timeout=20)
    except requests.ConnectionError as e:  # proxy machine dropped or network down: not the job's fault
        raise Blocked(f"connection failed: {e}") from e
    if r.status_code in (403, 429, 999):
        raise Blocked(f"status {r.status_code}")
    if r.status_code != 200:
        return None
    if not urlparse(r.url).path.startswith("/jobs/view/"):  # bounced to the login wall: throttled
        raise Blocked(f"redirected to {urlparse(r.url).path}")
    div = BeautifulSoup(r.text, "html.parser").find("div", class_="show-more-less-html__markup")
    if not div:
        return None
    div.attrs.clear()
    return description_fields(div.prettify(formatter="html"), DescriptionFormat.MARKDOWN)["description"]


def refetch(con: sqlite3.Connection, limit: int = 20, pause: float = 8.0, fetch=None, sleep=time.sleep, proxies=None,
            progress: Callable[[str, float], None] | None = None) -> dict:
    urls = pending(con, limit)
    if not urls:
        return {"tried": 0, "filled": 0, "blocked": False}
    fetch = fetch or (lambda u, s=_session(proxies): fetch_linkedin(s, u))
    filled = tried = 0
    for i, url in enumerate(urls):
        if progress:
            progress(f"fetching missing descriptions ({i + 1}/{len(urls)})", i / len(urls))
        if i:
            sleep(random.uniform(0.5, 1.5) * pause)
        tried += 1
        try:
            desc = fetch(url)
        except Blocked as e:
            log.info("description refetch stopped, LinkedIn is throttling: %s", e)
            return {"tried": tried, "filled": filled, "blocked": True}
        except Exception as e:
            log.warning("description refetch %s: %s", url, e)
            desc = None
        filled += store.set_description(con, url, desc)
    return {"tried": tried, "filled": filled, "blocked": False}
