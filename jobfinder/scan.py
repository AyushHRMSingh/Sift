import logging
import random
import time
from typing import Callable

import pandas as pd
from jobspy import scrape_jobs

from . import packs, settings, store
from .proxies import live as live_proxies

log = logging.getLogger("jobfinder.scan")


def clean(df: pd.DataFrame, city: str, term: str) -> pd.DataFrame:
    """Local relevance filter: right city, dev title, not senior."""
    if df is None or df.empty:
        return pd.DataFrame()
    ctx = packs.active()
    t = df["title"].fillna("")
    keep = t.str.contains(ctx.field.title_include)
    if ctx.field.title_exclude is not None:
        keep &= ~t.str.contains(ctx.field.title_exclude)
    df = df[keep]
    df = df[df["location"].map(lambda l: ctx.region.city_matches(l, city))].copy()
    df["search_city"], df["search_term"] = city, term
    return df


def _scrape(sites, term, city, n, days, full, region, proxies) -> tuple[pd.DataFrame, dict]:
    df = scrape_jobs(site_name=list(sites), search_term=term,
                     google_search_term=region.google_term.format(term=term, city=city),
                     location=region.location.format(term=term, city=city), results_wanted=n,
                     hours_old=max(1, int(days * 24)), country_indeed=region.indeed_country, fetch_description=full, verbose=0,
                     proxies=proxies)
    return df, dict(df.attrs.get("errors") or {})


def _search(term, city, sites, n, days, full, region, proxies=None, scrape=_scrape,
            linkedin_full: bool = False) -> tuple[pd.DataFrame, dict]:
    """One search. Returns the jobs and {site: error} for the boards that failed (usually blocked).
    LinkedIn never fetches job pages here: opening ~30 of them right after each search is the burst that
    gets us blocked. Its descriptions come later from descriptions.refetch, one page at a time, unless
    `linkedin_full` (the laptop worker, which can take the pace) asks for them now."""
    linkedin = [s for s in sites if s == "linkedin"]
    others = [s for s in sites if s != "linkedin"]
    frames, errors = [], {}
    for group, fetch in ((others, full), (linkedin, full and linkedin_full)):
        if group:
            df, err = scrape(group, term, city, n, days, fetch, region, proxies)
            frames.append(df)
            errors.update(err)
    frames = [f for f in frames if f is not None and not f.empty]
    return (pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()), errors


def pace_linkedin(pause: float) -> None:
    """JobSpy waits only 3-7s between a LinkedIn search's result pages, and LinkedIn blocks after a couple of
    quick requests. Stretch that gap to the same pace as the searches themselves."""
    try:
        from jobspy.linkedin import LinkedIn
        LinkedIn.delay = (max(3.0, 0.5 * pause), max(7.0, 1.5 * pause))
    except Exception:  # JobSpy internals moved: keep its own pacing
        pass


LINKEDIN_QUICK_RETRIES = 2  # same search again after 30-60s before treating the IP as blocked


class LinkedInGate:
    """Hands out one IP per LinkedIn search, taking turns. An IP LinkedIn blocks gets no more LinkedIn
    searches this round: knocking again only stretches the block. None means a direct connection."""
    ALL_BLOCKED = object()

    def __init__(self, proxies: list[str] | None):
        self.ips = list(proxies) if proxies else [None]
        self.blocked: set = set()
        self.turn = 0

    def take(self):
        free = [ip for ip in self.ips if ip not in self.blocked]
        if not free:
            return self.ALL_BLOCKED
        ip = free[self.turn % len(free)]
        self.turn += 1
        return ip

    def block(self, ip) -> None:
        self.blocked.add(ip)
        log.info("LinkedIn blocked %s; resting it for the rest of this round", ip or "direct")


class LocalSink:
    """Scan results straight into this machine's database (the server scanning for itself)."""

    def start(self) -> None:
        self.con = store.connect()
        self.scan_id = self.con.execute("INSERT INTO scans (started) VALUES (?)", (store.now(),)).lastrowid
        self.con.commit()

    def save(self, df: pd.DataFrame) -> int:
        return store.upsert(self.con, df) if len(df) else 0

    def finish(self, added: int, seen: int, errors: list[str]) -> None:
        self.con.execute("UPDATE scans SET finished=?, added=?, seen=?, errors=? WHERE id=?",
                         (store.now(), added, seen, "\n".join(errors) or None, self.scan_id))
        self.con.commit()
        self.con.close()


def run_scan(queries, cities, sites, n=30, days=7, full=True, pause=20.0, retries=3, retry_wait=30 * 60,
             progress: Callable[[str, float], None] | None = None, sleep=time.sleep, search=_search,
             sink=None, linkedin_full: bool = False) -> dict:
    """Scrape every (query, city) pair, slowly, and store results. A board that fails (LinkedIn blocking us,
    mostly) is retried for that pair after a wait, up to `retries` more rounds. One failure never aborts the scan."""
    sink = sink or LocalSink()
    sink.start()

    def keep(df, city, term):
        df = clean(df, city, term)
        return len(df), sink.save(df) if len(df) else 0

    region = packs.active().region
    todo = [(q, c, list(sites)) for q in queries for c in cities]
    added = seen = 0
    errors: dict[tuple, str] = {}
    pace_linkedin(pause)
    for rnd in range(retries + 1):
        if rnd:
            if progress:
                progress(f"{len(todo)} searches blocked; retrying in {retry_wait / 60:.0f} min "
                         f"(round {rnd}/{retries})", 0.0)
            sleep(retry_wait)
        proxies = live_proxies()  # re-checked each round: a proxy machine may come back or drop during the wait
        gate = LinkedInGate(proxies)  # every IP gets a fresh chance each round
        failed = []
        asked_linkedin = False
        for i, (term, city, boards) in enumerate(todo):
            if progress:
                progress(f"{term} · {city}" + (f" (retry {rnd})" if rnd else ""), i / len(todo))
            if i:  # the long pause protects LinkedIn; other boards only need a breather
                sleep(random.uniform(0.5, 1.5) * (pause if asked_linkedin else min(pause, 5)))
            asked_linkedin = False
            others = [b for b in boards if b != "linkedin"]
            bad: dict[str, str] = {}
            if others:
                try:
                    df, err = search(term, city, others, n, days, full, region, proxies)
                    k, a = keep(df, city, term)
                    seen, added = seen + k, added + a
                    bad.update(err)
                except Exception as e:
                    bad.update({b: str(e) for b in others})
            if "linkedin" in boards:
                ip = gate.take()
                if ip is LinkedInGate.ALL_BLOCKED:
                    bad["linkedin"] = "skipped: LinkedIn blocked every IP this round"
                else:
                    asked_linkedin = True
                    for attempt in range(LINKEDIN_QUICK_RETRIES + 1):
                        if attempt:  # LinkedIn's 429s come and go: the same request often passes a minute later
                            if progress:
                                progress(f"{term} · {city}: LinkedIn said wait; trying again shortly", i / len(todo))
                            sleep(random.uniform(30, 60))
                        try:
                            df, err = search(term, city, ["linkedin"], n, days, full, region,
                                             None if ip is None else [ip],
                                             **({"linkedin_full": True} if linkedin_full else {}))
                            k, a = keep(df, city, term)
                            seen, added = seen + k, added + a
                        except Exception as e:
                            err = {"linkedin": str(e)}
                        if "linkedin" not in err:
                            break
                    if "linkedin" in err:
                        gate.block(ip)
                        bad["linkedin"] = err["linkedin"]
            for b, e in bad.items():
                errors[(term, city, b)] = e
            for b in boards:
                if b not in bad:
                    errors.pop((term, city, b), None)
            if bad:
                failed.append((term, city, list(bad)))
        todo = failed
        if not todo:
            break
    msgs = [f"{t} · {c} · {b}: {e}" for (t, c, b), e in errors.items()]
    sink.finish(added, seen, msgs)
    if progress:
        progress("done", 1.0)
    return {"added": added, "seen": seen, "errors": msgs}
