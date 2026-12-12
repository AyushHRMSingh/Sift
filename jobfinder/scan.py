import logging
import queue
import random
import threading
import time
from typing import Callable

import pandas as pd
from jobspy import scrape_jobs

from . import linkedin, packs, store, wellfound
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
                     hours_old=max(1, int(days * 24)), country_indeed=region.indeed_country, fetch_description=full,
                     verbose=0, proxies=proxies)
    errors = dict(df.attrs.get("errors") or {})
    if "job_url_direct" in df:  # the company's own application page, when the board knows it
        df = df.rename(columns={"job_url_direct": "apply_url"})
    return df, errors


def _search(term, city, sites, n, days, full, region, proxies=None) -> tuple[pd.DataFrame, dict]:
    """One search on the JobSpy boards (everything but LinkedIn). Returns the jobs and {site: error}."""
    return _scrape(list(sites), term, city, n, days, full, region, proxies)


def linkedin_jobs(client, term, city, n, days, region, details=True, known=lambda urls: set()):
    """One LinkedIn search through `client`, filtered like every board, plus the job page of each job that passed
    the filter and isn't stored with a description yet. Returns (jobs, search_done, blocked): search_done is False
    when the IP gave out mid-search (the search is retried); `blocked` is the Blocked error that retired the IP."""
    blocked, done = None, True
    try:
        cards = linkedin.search(client, term, region.location.format(term=term, city=city), days * 24, n)
    except linkedin.Blocked as e:
        cards, blocked, done = e.partial, e, False
    df = clean(pd.DataFrame(cards), city, term)
    if details and done and len(df):
        have = known(df["job_url"].tolist())
        recs = df.to_dict("records")
        for rec in recs:
            if rec["job_url"] in have:
                continue
            try:
                page = linkedin.posting(client, rec["job_url"])
            except linkedin.Blocked as e:  # the search itself is in: keep it; refetch fills the rest later
                blocked = e
                break
            for k, v in (page or {}).items():
                if v is not None and (k == "description" or rec.get(k) is None or pd.isna(rec.get(k))):
                    rec[k] = v
        df = pd.DataFrame(recs)
    return df, done, blocked


def _linkedin_round(items, ips, make_client, fetch, on_result) -> tuple[list, set]:
    """Run LinkedIn work `items` once each, one thread per IP, taking work from a shared queue so a faster IP does
    more. fetch(client, item) -> (df, done, blocked). An IP that LinkedIn won't answer for minutes leaves; the item it
    was on goes back on the queue. on_result(item, df, error_or_None) runs on this thread.
    Returns (items nobody could do, IPs that gave out)."""
    work: queue.Queue = queue.Queue()
    for it in items:
        work.put(it)
    results: queue.Queue = queue.Queue()
    unsettled = [len(items)]  # searches not yet done or failed; a requeued one still counts
    lock = threading.Lock()

    def settle():
        with lock:
            unsettled[0] -= 1

    def run(ip):
        try:
            client = make_client(ip)
            while True:
                try:
                    item = work.get(timeout=0.2)
                except queue.Empty:
                    with lock:
                        if unsettled[0] <= 0:
                            return
                    continue  # another IP may still hand a search back
                try:
                    df, done, blocked = fetch(client, item)
                except Exception as e:  # a bug or an odd page: this search fails, the IP carries on
                    log.exception("LinkedIn search %s failed", item)
                    results.put(("result", item, pd.DataFrame(), str(e)))
                    settle()
                    continue
                if done:
                    results.put(("result", item, df, None))
                    settle()
                else:
                    results.put(("partial", item, df, str(blocked)))
                    work.put(item)
                if blocked:
                    results.put(("blocked", ip, client, str(blocked)))
                    return
        finally:
            results.put(("exit", ip, None, None))

    threads = [threading.Thread(target=run, args=(ip,), daemon=True, name=f"linkedin-{i}") for i, ip in enumerate(ips)]
    for t in threads:
        t.start()
    running, last_error, gave_out = len(threads), "LinkedIn refused every IP", set()
    while running:
        kind, a, b, c = results.get()
        if kind == "exit":
            running -= 1
        elif kind == "blocked":
            gave_out.add(a)
            last_error = f"LinkedIn kept refusing: {c}"
            log.info("LinkedIn kept refusing %s (%s); resting it for the rest of this round",
                     getattr(b, "name", None) or a or "direct", c)
        elif kind == "partial":
            on_result(a, b, "partial")
        else:
            on_result(a, b, c)
    left = []
    while not work.empty():
        left.append(work.get_nowait())
    for it in left:
        on_result(it, pd.DataFrame(), last_error)
    return left, gave_out


OWN_BOARDS = ("linkedin", "wellfound")  # scraped by Sift's own clients, not JobSpy


def _wellfound_round(items, n, days, full, client, keep_df, known, errors, failed, tick) -> None:
    """Wellfound, one IP, one request at a time: each role-and-city listing once, then the pages of new jobs."""
    seen_roles: set = set()
    pages: list[dict] = []
    for i, (term, city) in enumerate(items):
        try:
            jobs = wellfound.search(client, term, city, n, days, seen_roles)
            err = None
        except linkedin.Blocked as e:
            jobs, err = e.partial, f"Wellfound kept refusing: {e}"
            seen_roles.discard((wellfound.role_for(term), wellfound.city_slug(city)))  # unfinished: retry it
        df = clean(pd.DataFrame(jobs), city, term)
        if len(df):
            keep_df(df)
            if full:
                have = known(df["job_url"].tolist())
                pages += [r for r in df.to_dict("records") if r["job_url"] not in have]
        if err:  # Wellfound is refusing: this search and the rest wait for the next round
            for t, c in items[i:]:
                errors[(t, c, "wellfound")] = err
                failed.setdefault("wellfound", []).append((t, c))
                tick(f"{t} · {c} · Wellfound")
            return
        errors.pop((term, city, "wellfound"), None)
        tick(f"{term} · {city} · Wellfound")
    for rec in {r["job_url"]: r for r in pages}.values():
        try:
            page = wellfound.job(client, rec["job_url"])
        except linkedin.Blocked:
            break  # descriptions are a bonus; the jobs are already in
        except Exception:  # one odd page must not end the scan
            log.exception("wellfound job page %s", rec["job_url"])
            continue
        if page and page.get("description"):
            keep_df(pd.DataFrame([{**rec, **page}]))


class LocalSink:
    """Scan results straight into this machine's database (the server scanning for itself)."""

    def start(self) -> None:
        self.con = store.connect()
        self.scan_id = self.con.execute("INSERT INTO scans (started) VALUES (?)", (store.now(),)).lastrowid
        self.con.commit()

    def save(self, df: pd.DataFrame) -> int:
        return store.upsert(self.con, df) if len(df) else 0

    def known(self, urls: list[str]) -> set[str]:
        """Called from the LinkedIn threads: its own connection."""
        con = store.connect()
        try:
            return store.described(con, urls)
        finally:
            con.close()

    def finish(self, added: int, seen: int, errors: list[str]) -> None:
        self.con.execute("UPDATE scans SET finished=?, added=?, seen=?, errors=? WHERE id=?",
                         (store.now(), added, seen, "\n".join(errors) or None, self.scan_id))
        self.con.commit()
        self.con.close()


def run_scan(queries, cities, sites, n=30, days=7, full=True, pause=20.0, retries=3, retry_wait=30 * 60,
             progress: Callable[[str, float], None] | None = None, sleep=time.sleep, search=_search,
             sink=None, linkedin_details: bool = True, linkedin_client=None, linkedin_fetch=linkedin_jobs,
             linkedin_page=linkedin.posting, wellfound_client=None) -> dict:
    """Scrape every (query, city) pair and store results. The JobSpy boards go one search at a time with a short
    breather; LinkedIn goes through linkedin.Client, one thread per live IP, retrying refusals itself. A search a
    board still refused is tried again after `retry_wait`, up to `retries` more rounds. One failure never aborts
    the scan. LinkedIn does every search first, then the job pages of new jobs (descriptions, applicant counts). `pause` only spaces the JobSpy boards' searches now: LinkedIn paces itself."""
    sink = sink or LocalSink()
    sink.start()
    known = getattr(sink, "known", lambda urls: set())
    make_client = linkedin_client or (lambda ip: linkedin.Client(ip, sleep=sleep))
    wellfound_client = wellfound_client or (lambda: wellfound.client(sleep=sleep))
    region = packs.active().region
    others = [s for s in sites if s not in OWN_BOARDS]
    todo: dict[str, list] = {}
    if others:
        todo["others"] = [(q, c, others) for q in queries for c in cities]
    if "wellfound" in sites:
        todo["wellfound"] = [(q, c) for q in queries for c in cities]
    if "linkedin" in sites:
        todo["linkedin"] = [(q, c) for q in queries for c in cities]
    added = seen = 0
    errors: dict[tuple, str] = {}

    def keep(df, city, term):
        nonlocal added, seen
        df = clean(df, city, term)
        seen += len(df)
        added += sink.save(df) if len(df) else 0

    for rnd in range(retries + 1):
        if rnd:
            n_left = sum(map(len, todo.values()))
            if progress:
                progress(f"{n_left} searches refused; retrying in {retry_wait / 60:.0f} min (round {rnd}/{retries})", 0.0)
            sleep(retry_wait)
        total = max(1, sum(map(len, todo.values())))
        done_n = 0
        failed: dict[str, list] = {}

        def tick(label):
            nonlocal done_n
            done_n += 1
            if progress:
                progress(label + (f" (retry {rnd})" if rnd else ""), done_n / total)

        proxies = live_proxies() if todo.get("others") else None
        for i, (term, city, boards) in enumerate(todo.get("others", [])):
            if i:
                sleep(random.uniform(0.5, 1.5) * min(pause, 5))
            try:
                df, err = search(term, city, boards, n, days, full, region, proxies)
                keep(df, city, term)
            except Exception as e:
                err = {b: str(e) for b in boards}
            for b in boards:
                if b in err:
                    errors[(term, city, b)] = err[b]
                else:
                    errors.pop((term, city, b), None)
            bad = [b for b in boards if b in err]
            if bad:
                failed.setdefault("others", []).append((term, city, bad))
            tick(f"{term} · {city}")

        if todo.get("wellfound"):
            def keep_wf(df):
                nonlocal added, seen
                seen += len(df)
                added += sink.save(df)
            _wellfound_round(todo["wellfound"], n, days, full, wellfound_client(), keep_wf, known, errors, failed, tick)

        if todo.get("linkedin"):
            ips = live_proxies() or [None]  # re-checked each round: a proxy machine may come back or drop
            if progress:
                progress(f"LinkedIn: {len(todo['linkedin'])} searches over {len(ips)} IP(s)", done_n / total)
            pages: list[dict] = []  # jobs whose page (description, applicants, apply mode) to fetch afterwards

            def fetch(client, item):
                return linkedin_fetch(client, item[0], item[1], n, days, region, False, known)

            def on_result(item, df, err):
                nonlocal added, seen
                term, city = item
                if len(df):  # saved before anything else: what a search got is kept even if it failed later
                    df = df.assign(search_city=city, search_term=term)
                    seen += len(df)
                    added += sink.save(df)
                    if full and linkedin_details:
                        have = known(df["job_url"].tolist())
                        pages.extend(r for r in df.to_dict("records") if r["job_url"] not in have)
                if err == "partial":
                    return  # the search went back on the queue
                if err:
                    errors[(term, city, "linkedin")] = err
                    failed.setdefault("linkedin", []).append(item)
                else:
                    errors.pop((term, city, "linkedin"), None)
                tick(f"{term} · {city} · LinkedIn")

            _, gave_out = _linkedin_round(todo["linkedin"], ips, make_client, fetch, on_result)
            # Every search first, so all jobs are in within minutes; then their pages, over the IPs still answering.
            # A page that can't be had now is left to the description refetch, never retried as a failed search.
            page_ips = [ip for ip in ips if ip not in gave_out]
            pages = list({r["job_url"]: r for r in pages}.values())
            if pages and page_ips:
                got = [0]

                def fetch_page(client, rec):
                    try:
                        page = linkedin_page(client, rec["job_url"])
                    except linkedin.Blocked as e:
                        return pd.DataFrame(), False, e
                    out = {**rec, **{k: v for k, v in (page or {}).items()
                                     if v is not None and (k == "description" or pd.isna(rec.get(k)))}}
                    return pd.DataFrame([out]), True, None

                def on_page(rec, df, err):
                    got[0] += 1
                    if len(df):
                        sink.save(df)
                    if progress and err != "partial":
                        progress(f"LinkedIn job pages {got[0]}/{len(pages)}", done_n / total)

                _linkedin_round(pages, page_ips, make_client, fetch_page, on_page)
        todo = failed
        if not todo:
            break
    msgs = [f"{t} · {c} · {b}: {e}" for (t, c, b), e in errors.items()]
    sink.finish(added, seen, msgs)
    if progress:
        progress("done", 1.0)
    return {"added": added, "seen": seen, "errors": msgs}
