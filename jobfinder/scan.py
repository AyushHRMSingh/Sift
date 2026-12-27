import logging
import math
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
    raw = len(cards)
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
    df.attrs["raw"] = raw  # what LinkedIn sent before the filter: board health tells "nothing found" from "all dropped"
    return df, done, blocked


def _linkedin_round(items, ips, make_client, fetch, on_result, stop=None) -> tuple[list, set]:
    """Run LinkedIn work `items` once each, one thread per IP, taking work from a shared queue so a faster IP does
    more. fetch(client, item) -> (df, done, blocked). An IP that LinkedIn won't answer for minutes leaves; the item it
    was on goes back on the queue. on_result(item, df, error_or_None) runs on this thread.
    Returns (items nobody could do, IPs that gave out). Once `stop` is set the threads finish what they are on and
    leave; the items still queued are handed back without being reported as failures."""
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
                if stop is not None and stop.is_set():
                    return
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
    if stop is None or not stop.is_set():
        for it in left:
            on_result(it, pd.DataFrame(), last_error)
    return left, gave_out


OWN_BOARDS = ("linkedin", "wellfound")  # scraped by Sift's own clients, not JobSpy
GROUPS = ("others", "wellfound", "linkedin")


def plan(queries, cities, sites) -> dict[str, list]:
    """Every search a scan makes, by who makes it: the JobSpy boards together (one call covers them all), then
    Wellfound, then LinkedIn. A scan's refused searches come back in this same shape (`failed`) to be retried."""
    others = [s for s in sites if s not in OWN_BOARDS]
    todo: dict[str, list] = {}
    if others:
        todo["others"] = [(q, c, others) for q in queries for c in cities]
    if "wellfound" in sites:
        todo["wellfound"] = [(q, c) for q in queries for c in cities]
    if "linkedin" in sites:
        todo["linkedin"] = [(q, c) for q in queries for c in cities]
    return todo


def _stopped(stop) -> bool:
    return stop is not None and stop.is_set()


def _wellfound_round(items, n, days, full, client, keep_df, known, errors, failed, tick, boards, stop=None) -> None:
    """Wellfound, one IP, one request at a time: each role-and-city listing once, then the pages of new jobs."""
    seen_roles: set = set()
    pages: list[dict] = []
    for i, (term, city) in enumerate(items):
        if _stopped(stop):
            return
        try:
            jobs = wellfound.search(client, term, city, n, days, seen_roles)
            err = None
        except linkedin.Blocked as e:
            jobs, err = e.partial, f"Wellfound kept refusing: {e}"
            seen_roles.discard((wellfound.role_for(term), wellfound.city_slug(city)))  # unfinished: retry it
        df = clean(pd.DataFrame(jobs), city, term)
        boards["wellfound"][0] += len(jobs)
        boards["wellfound"][1] += len(df)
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
        if _stopped(stop):
            return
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

    def finish(self, added: int, seen: int, errors: list[str], **_) -> None:
        self.con.execute("UPDATE scans SET finished=?, added=?, seen=?, errors=? WHERE id=?",
                         (store.now(), added, seen, "\n".join(errors) or None, self.scan_id))
        self.con.commit()
        self.con.close()


def _wait(seconds: float, sleep, stop, progress, label: str) -> None:
    """Sit out a refusal before the next retry round. With a `stop` event the wait goes a minute at a time,
    reporting the time left (which is also when the laptop hears about Stop), and ends early once stopped."""
    if stop is None:
        if progress:
            progress(f"{label}; retrying in {seconds / 60:.0f} min", 0.0)
        sleep(seconds)
        return
    left = seconds
    while left > 0 and not stop.is_set():
        if progress:
            progress(f"{label}; retrying in {math.ceil(left / 60)} min", 0.0)
        step = min(60.0, left)
        sleep(step)
        left -= step


def run_scan(queries, cities, sites, n=30, days=7, full=True, pause=20.0, retries=3, retry_wait=30 * 60,
             progress: Callable[[str, float], None] | None = None, sleep=time.sleep, search=_search,
             sink=None, linkedin_details: bool = True, linkedin_client=None, linkedin_fetch=linkedin_jobs,
             linkedin_page=linkedin.posting, wellfound_client=None, stop=None) -> dict:
    """Scrape every (query, city) pair and store results. The JobSpy boards go one search at a time with a short
    breather; LinkedIn goes through linkedin.Client, one thread per live IP, retrying refusals itself. A search a
    board still refused is tried again after `retry_wait`, up to `retries` more rounds. One failure never aborts
    the scan. LinkedIn does every search first, then the job pages of new jobs (descriptions, applicant counts).
    `pause` only spaces the JobSpy boards' searches: LinkedIn paces itself.

    Setting the `stop` event ends the scan after the search in hand, or cuts a retry wait short.
    Returns {"added", "seen", "errors", "failed", "boards", "stopped", "searches"}: `failed` is what was still
    refused at the end, `boards` {site: [jobs the board returned, jobs kept by the title and city filter]} over all
    rounds, `searches` {site: searches in the scan}."""
    sink = sink or LocalSink()
    sink.start()
    todo = plan(queries, cities, sites)
    searches: dict[str, int] = {}
    for _, _, bs in todo.get("others", []):
        for b in bs:
            searches[b] = searches.get(b, 0) + 1
    for group in ("wellfound", "linkedin"):
        if todo.get(group):
            searches[group] = len(todo[group])
    boards: dict[str, list[int]] = {b: [0, 0] for b in searches}
    added = seen = 0
    errors: dict[tuple, str] = {}
    for rnd in range(retries + 1):
        if rnd:
            _wait(retry_wait, sleep, stop, progress,
                  f"{sum(map(len, todo.values()))} searches refused (round {rnd}/{retries})")
        if _stopped(stop):
            break
        res = _pass(todo, rnd, n, days, full, pause, progress, sleep, search, sink, linkedin_details,
                    linkedin_client, linkedin_fetch, linkedin_page, wellfound_client, stop, boards)
        added, seen = added + res["added"], seen + res["seen"]
        errors = res["errors"]  # a round only re-runs what failed before, so its errors are what's still failing
        todo = res["failed"]
        if not todo:
            break
    stopped = _stopped(stop)
    msgs = [f"{t} · {c} · {b}: {e}" for (t, c, b), e in errors.items()]
    if stopped:
        todo = {}
        msgs.append("Stopped before the end, as asked; searches not yet run were skipped.")
    sink.finish(added, seen, msgs, failed=todo, boards=boards, stopped=stopped, searches=searches)
    if progress:
        progress("done", 1.0)
    return {"added": added, "seen": seen, "errors": msgs, "failed": todo, "boards": boards, "stopped": stopped,
            "searches": searches}


def _pass(todo, retry, n, days, full, pause, progress, sleep, search, sink, linkedin_details, linkedin_client,
          linkedin_fetch, linkedin_page, wellfound_client, stop, boards) -> dict:
    """One round over the searches in `todo`. Returns {"added", "seen", "errors", "failed"}, `failed` shaped like
    `todo`, and adds what each board returned to `boards`."""
    known = getattr(sink, "known", lambda urls: set())
    make_client = linkedin_client or (lambda ip: linkedin.Client(ip, sleep=sleep))
    wellfound_client = wellfound_client or (lambda: wellfound.client(sleep=sleep))
    region = packs.active().region
    added = seen = 0
    errors: dict[tuple, str] = {}
    failed: dict[str, list] = {}
    total = max(1, sum(map(len, todo.values())))
    done_n = 0

    def tick(label):
        nonlocal done_n
        done_n += 1
        if progress:
            progress(label + (f" (retry {retry})" if retry else ""), done_n / total)

    def keep(df, city, term):
        nonlocal added, seen
        if df is None or not len(df):
            return
        for site, k in df["site"].value_counts().items() if "site" in df else ():
            boards.setdefault(site, [0, 0])[0] += int(k)
        df = clean(df, city, term)
        for site, k in df["site"].value_counts().items() if len(df) and "site" in df else ():
            boards.setdefault(site, [0, 0])[1] += int(k)
        seen += len(df)
        added += sink.save(df) if len(df) else 0

    proxies = live_proxies() if todo.get("others") else None
    for i, (term, city, bs) in enumerate(todo.get("others", [])):
        if _stopped(stop):
            break
        if i:
            sleep(random.uniform(0.5, 1.5) * min(pause, 5))
        try:
            df, err = search(term, city, bs, n, days, full, region, proxies)
            keep(df, city, term)
        except Exception as e:
            err = {b: str(e) for b in bs}
        for b in bs:
            if b in err:
                errors[(term, city, b)] = err[b]
        bad = [b for b in bs if b in err]
        if bad:
            failed.setdefault("others", []).append((term, city, bad))
        tick(f"{term} · {city}")

    if todo.get("wellfound") and not _stopped(stop):
        def keep_wf(df):
            nonlocal added, seen
            seen += len(df)
            added += sink.save(df)
        boards.setdefault("wellfound", [0, 0])
        _wellfound_round(todo["wellfound"], n, days, full, wellfound_client(), keep_wf, known, errors, failed, tick,
                         boards, stop)

    if todo.get("linkedin") and not _stopped(stop):
        boards.setdefault("linkedin", [0, 0])
        ips = live_proxies() or [None]  # re-checked each round: a proxy machine may come back or drop
        if progress:
            progress(f"LinkedIn: {len(todo['linkedin'])} searches over {len(ips)} IP(s)", done_n / total)
        pages: list[dict] = []  # jobs whose page (description, applicants, apply mode) to fetch afterwards

        def fetch(client, item):
            return linkedin_fetch(client, item[0], item[1], n, days, region, False, known)

        def on_result(item, df, err):
            nonlocal added, seen
            term, city = item
            boards["linkedin"][0] += int(df.attrs.get("raw", len(df)))
            boards["linkedin"][1] += len(df)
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

        _, gave_out = _linkedin_round(todo["linkedin"], ips, make_client, fetch, on_result, stop)
        # Every search first, so all jobs are in within minutes; then their pages, over the IPs still answering.
        # A page that can't be had now is left to the description refetch, never retried as a failed search.
        page_ips = [ip for ip in ips if ip not in gave_out]
        pages = list({r["job_url"]: r for r in pages}.values())
        if pages and page_ips and not _stopped(stop):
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

            _linkedin_round(pages, page_ips, make_client, fetch_page, on_page, stop)
    return {"added": added, "seen": seen, "errors": errors, "failed": failed}
