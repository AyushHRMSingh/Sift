"""Fill in LinkedIn descriptions that a scan couldn't fetch. A batch per run through the patient LinkedIn
client; a run stops once LinkedIn has refused every IP for minutes, so the next run starts fresh."""
import logging
import random
import sqlite3
import time
from typing import Callable

from . import linkedin, store

log = logging.getLogger("jobfinder.descriptions")
MAX_TRIES = 3  # after this many failed fetches a job is shown without a description
WAIT_HOURS = 12  # ...and after this long it is shown anyway, while fetching keeps trying


Blocked = linkedin.Blocked


def pending(con: sqlite3.Connection, limit: int) -> list[str]:
    """Unswiped LinkedIn jobs still missing a description, newest first."""
    return [r[0] for r in con.execute(
        "SELECT job_url FROM jobs WHERE site='linkedin' AND status='new' "
        f"AND LENGTH(COALESCE(description,'')) <= {store.MIN_DESC} AND COALESCE(desc_tries,0) < ? "
        "ORDER BY first_seen DESC LIMIT ?", (MAX_TRIES, limit))]


def fetch_linkedin(client: linkedin.Client, url: str) -> str | None:
    """The posting's description as markdown, None if the job or its description is gone.
    Raises Blocked when LinkedIn keeps refusing this IP."""
    page = linkedin.posting(client, url)
    return page["description"] if page else None


def fetcher(proxies=None, sleep=time.sleep) -> Callable[[str], str | None]:
    """fetch(url) over the given IPs: stays on one until LinkedIn keeps refusing it, then moves to the next;
    raises Blocked once every IP has given out."""
    clients = [linkedin.Client(p, sleep=sleep) for p in (proxies or [None])]

    def fetch(url):
        while clients:
            try:
                return fetch_linkedin(clients[0], url)
            except Blocked as e:
                log.info("descriptions: LinkedIn kept refusing %s (%s)", clients[0].name, e)
                clients.pop(0)
        raise Blocked("LinkedIn refused every IP")
    return fetch


def refetch(con: sqlite3.Connection, limit: int = 20, pause: float = 0.0, fetch=None, sleep=time.sleep, proxies=None,
            progress: Callable[[str, float], None] | None = None, stop=None) -> dict:
    urls = pending(con, limit)
    if not urls:
        return {"tried": 0, "filled": 0, "blocked": False}
    fetch = fetch or fetcher(proxies, sleep)
    filled = tried = 0
    for i, url in enumerate(urls):
        if stop is not None and stop.is_set():
            break
        if progress:
            progress(f"fetching missing descriptions ({i + 1}/{len(urls)})", i / len(urls))
        if i and pause:  # the LinkedIn client paces itself; this is extra spacing on top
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
