import random
import time
from typing import Callable

import pandas as pd
from jobspy import scrape_jobs

from . import packs, settings, store
from .proxies import live as live_proxies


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


def _search(term, city, sites, n, days, full, region, proxies=None, scrape=_scrape) -> tuple[pd.DataFrame, dict]:
    """One search. Returns the jobs and {site: error} for the boards that failed (usually blocked).
    LinkedIn never fetches job pages here: opening ~30 of them right after each search is the burst that
    gets us blocked. Its descriptions come later from descriptions.refetch, one page at a time."""
    linkedin = [s for s in sites if s == "linkedin"]
    others = [s for s in sites if s != "linkedin"]
    frames, errors = [], {}
    for group, fetch in ((others, full), (linkedin, False)):
        if group:
            df, err = scrape(group, term, city, n, days, fetch, region, proxies)
            frames.append(df)
            errors.update(err)
    frames = [f for f in frames if f is not None and not f.empty]
    return (pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()), errors


def run_scan(queries, cities, sites, n=30, days=7, full=True, pause=20.0, retries=3, retry_wait=20 * 60,
             progress: Callable[[str, float], None] | None = None, sleep=time.sleep, search=_search) -> dict:
    """Scrape every (query, city) pair, slowly, and store results. A board that fails (LinkedIn blocking us,
    mostly) is retried for that pair after a wait, up to `retries` more rounds. One failure never aborts the scan."""
    con = store.connect()
    scan_id = con.execute("INSERT INTO scans (started) VALUES (?)", (store.now(),)).lastrowid
    con.commit()
    region = packs.active().region
    todo = [(q, c, list(sites)) for q in queries for c in cities]
    added = seen = 0
    errors: dict[tuple, str] = {}
    proxies = live_proxies()
    for rnd in range(retries + 1):
        if rnd:
            proxies = live_proxies()  # a proxy machine may have come back (or dropped) during the wait
            if progress:
                progress(f"{len(todo)} searches blocked; retrying in {retry_wait / 60:.0f} min "
                         f"(round {rnd}/{retries})", 0.0)
            sleep(retry_wait)
        failed = []
        for i, (term, city, boards) in enumerate(todo):
            if progress:
                progress(f"{term} · {city}" + (f" (retry {rnd})" if rnd else ""), i / len(todo))
            if i:
                sleep(random.uniform(0.5, 1.5) * pause)
            try:
                df, bad = search(term, city, boards, n, days, full, region, proxies)
                df = clean(df, city, term)
                seen += len(df)
                added += store.upsert(con, df) if len(df) else 0
            except Exception as e:
                bad = {b: str(e) for b in boards}
            for b, err in bad.items():
                errors[(term, city, b)] = err
            for b in boards:
                if b not in bad:
                    errors.pop((term, city, b), None)
            if bad:
                failed.append((term, city, list(bad)))
        todo = failed
        if not todo:
            break
    refetched = {}
    if full:
        from .descriptions import refetch
        refetched = refetch(con, limit=100, proxies=live_proxies(), pause=pause / 2, sleep=sleep, progress=progress)
    msgs = [f"{t} · {c} · {b}: {e}" for (t, c, b), e in errors.items()]
    con.execute("UPDATE scans SET finished=?, added=?, seen=?, errors=? WHERE id=?",
                (store.now(), added, seen, "\n".join(msgs) or None, scan_id))
    con.commit()
    con.close()
    if progress:
        progress("done", 1.0)
    return {"added": added, "seen": seen, "errors": msgs, "descriptions": refetched}
