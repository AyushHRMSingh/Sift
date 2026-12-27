"""Laptop worker: scrapes with this machine's IP and uploads the jobs to Sift.

    python -m jobfinder.worker

Reads SIFT_URL and SIFT_TOKEN from the environment or ~/.config/sift/worker.env. The Sift Scan page decides
what to scan and when (switch "Scans run on" to the laptop worker); this only does the work. Between scans
it fills in missing LinkedIn descriptions."""
import logging
import os
import sys
import threading
import time
from pathlib import Path

import pandas as pd
import requests

CONF = Path.home() / ".config" / "sift" / "worker.env"
POLL_SECONDS = 60
DESC_EVERY_SECONDS = 5 * 60
DESC_BATCH = 20
log = logging.getLogger("jobfinder.worker")


def load_conf(path: Path = CONF) -> tuple[str, str]:
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip().strip("\"'"))
    url, token = os.environ.get("SIFT_URL", "").rstrip("/"), os.environ.get("SIFT_TOKEN", "")
    if not url or not token:
        sys.exit(f"Set SIFT_URL and SIFT_TOKEN in {path}")
    return url, token


class Sift:
    """The Sift server's worker API. Waits out network trouble (a sleeping laptop, Wi-Fi drops)."""

    def __init__(self, url: str, token: str, sleep=time.sleep):
        self.url, self.sleep = url + "/api/worker", sleep
        self.http = requests.Session()
        self.lock = threading.Lock()  # the LinkedIn threads ask what's known while the main thread uploads
        self.http.headers.update({"Authorization": f"Bearer {token}", "User-Agent": "sift-worker"})

    def call(self, method: str, path: str, tries: int = 6, **kw) -> dict:
        for attempt in range(tries):
            try:
                with self.lock:
                    r = self.http.request(method, self.url + path, timeout=30, **kw)
            except requests.RequestException as e:
                err = str(e)
            else:
                if r.status_code == 404:
                    sys.exit("Sift refused the token: check SIFT_TOKEN here and WORKER_TOKEN in the server's .env")
                if r.ok:
                    return r.json()
                err = f"HTTP {r.status_code}"
            if attempt + 1 < tries:
                wait = min(300, 10 * 2 ** attempt)
                log.warning("Sift unreachable (%s); retrying in %ds", err, wait)
                self.sleep(wait)
        raise ConnectionError(f"Sift unreachable: {err}")


def _records(df: pd.DataFrame) -> list[dict]:
    from . import store
    out = []
    for rec in df.reindex(columns=store.COLS).astype(object).where(df.reindex(columns=store.COLS).notna(), None) \
            .to_dict("records"):
        out.append({k: v if v is None or isinstance(v, (str, int, float, bool)) else str(v) for k, v in rec.items()})
    return out


class RemoteSink:
    """Where run_scan puts its results when the laptop scans: uploaded to Sift as they come in. Sift answers each
    progress report with whether you pressed Stop; that sets `stop`, which run_scan watches."""

    def __init__(self, sift: Sift, stop: threading.Event | None = None):
        self.sift, self.stop = sift, stop or threading.Event()

    def start(self) -> None:
        self.scan_id = self.sift.call("POST", "/scan/start")["scan_id"]

    def save(self, df: pd.DataFrame) -> int:
        recs, added = _records(df), 0
        for i in range(0, len(recs), 100):
            added += self.sift.call("POST", f"/scan/{self.scan_id}/jobs", json={"jobs": recs[i:i + 100]})["added"]
        return added

    def known(self, urls: list[str]) -> set[str]:
        """Jobs Sift already has a description for, so the laptop skips their pages. Called from LinkedIn threads."""
        try:
            return set(self.sift.call("POST", "/known", tries=2, json={"urls": list(urls)[:500]})["urls"])
        except Exception:  # older server or a hiccup: fetch them all
            return set()

    def finish(self, added: int, seen: int, errors: list[str], **extra) -> None:
        """`extra`: failed (still refused at the end), boards and searches (for board health), stopped."""
        self.sift.call("POST", f"/scan/{self.scan_id}/finish", json={"added": added, "seen": seen, "errors": errors,
                                                                     **extra})

    def progress(self, message: str, fraction: float) -> None:
        try:  # never let a failed progress update stop the scan
            r = self.sift.call("POST", f"/scan/{self.scan_id}/progress", tries=1,
                               json={"message": message, "progress": fraction})
            if r.get("stop"):
                self.stop.set()
        except Exception:
            pass


def do_scan(sift: Sift, cfg: dict) -> dict:
    from . import packs
    from .scan import run_scan
    if cfg.get("fields"):
        os.environ["FIELDS"] = cfg["fields"]
    if cfg.get("region"):
        os.environ["REGION"] = cfg["region"]
    packs.configure()  # same field/region packs as the server, so the same jobs pass the filters
    sink = RemoteSink(sift)
    log.info("scan: %d searches, %.1f days back", len(cfg["queries"]) * len(cfg["cities"]), cfg["days"])
    # Stop on the Scan page reaches the laptop through the progress reports, which go out at least once a minute
    # (also while waiting to retry), and sets sink.stop
    res = run_scan(cfg["queries"], cfg["cities"], cfg["sites"], cfg["results"], cfg["days"], cfg["full"],
                   pause=cfg["pause"], retries=cfg["retries"], retry_wait=cfg["retry_wait"],
                   progress=lambda m, f: sink.progress(m, f) if hasattr(sink, "scan_id") else None,
                   sink=sink, linkedin_details=cfg["linkedin_full"], sleep=sink.stop.wait, stop=sink.stop)
    log.info("scan done: %d new, %d seen, %d errors", res["added"], res["seen"], len(res["errors"]))
    return res


def do_descriptions(sift: Sift, cfg: dict, fetch=None, sleep=time.sleep) -> dict:
    from .descriptions import Blocked, fetcher
    urls = sift.call("GET", "/descriptions/pending", params={"limit": DESC_BATCH})["urls"]
    if not urls:
        return {"tried": 0, "filled": 0, "blocked": False}
    fetch = fetch or fetcher(None, sleep)  # paces itself
    items, blocked = [], False
    for url in urls:
        try:
            desc = fetch(url)
        except Blocked as e:
            log.info("descriptions: LinkedIn is throttling (%s); stopping this round", e)
            blocked = True
            break
        except Exception as e:
            log.warning("description %s: %s", url, e)
            desc = None
        items.append({"url": url, "description": desc})
    filled = sift.call("POST", "/descriptions", json={"items": items})["filled"] if items else 0
    log.info("descriptions: %d tried, %d filled%s", len(items), filled, ", blocked" if blocked else "")
    return {"tried": len(items), "filled": filled, "blocked": blocked}


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    sift = Sift(*load_conf())
    sift.call("POST", "/hello")
    log.info("connected to %s", sift.url.removesuffix("/api/worker"))
    last_desc, warned = 0.0, False
    while True:
        try:
            cfg = sift.call("GET", "/config")
            if not cfg["laptop"]:
                if not warned:
                    log.info("Sift is set to scan on the server; waiting (switch it on the Scan page)")
                    warned = True
            else:
                warned = False
                if cfg["scan"]:
                    do_scan(sift, cfg)
                elif cfg["descriptions"] and time.monotonic() - last_desc >= DESC_EVERY_SECONDS:
                    do_descriptions(sift, cfg)
                    last_desc = time.monotonic()
        except ConnectionError as e:
            log.warning("%s; will try again", e)
        except Exception:
            log.exception("worker step failed")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
