"""API for the laptop worker: it scans with its own IP and uploads results here, and fills in LinkedIn
descriptions. Every call needs `Authorization: Bearer <WORKER_TOKEN>`; with no token set the API answers 404."""
import hmac
import os

import pandas as pd
from fastapi import APIRouter, HTTPException, Request

from .. import packs, settings, store
from ..descriptions import pending
from . import scheduler

router = APIRouter(prefix="/api/worker")
MAX_JOBS, MAX_DESC = 200, 100_000
TEXT_CAP = 1_000


def _auth(request: Request) -> None:
    sent = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not settings.WORKER_TOKEN or not hmac.compare_digest(sent.encode(), settings.WORKER_TOKEN.encode()):
        raise HTTPException(404)


def _seen(con) -> None:
    store.set_kv(con, "worker_seen", store.now())


async def _json(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "body must be JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be a JSON object")
    return body


def _idle() -> None:
    scheduler.state.update(running=False, message="idle", progress=0.0)


@router.post("/hello")
def hello(request: Request):
    """The worker process (re)started: any scan it had open died with it."""
    _auth(request)
    con = store.connect()
    try:
        dropped = con.execute("DELETE FROM scans WHERE finished IS NULL").rowcount
        con.commit()
        _seen(con)
    finally:
        con.close()
    _idle()
    return {"dropped": dropped}


@router.get("/config")
def config(request: Request):
    """What the worker should do now, and with which settings. Polled while the worker is idle."""
    _auth(request)
    con = store.connect()
    try:
        _seen(con)
        _idle()  # the worker only asks between jobs
        cfg = scheduler.get_config(con)
        laptop = scheduler.laptop_mode(cfg)
        requested = bool(store.get_kv(con, "scan_requested"))
        if laptop and not scheduler._lock.locked():
            # The worker only asks while idle, so a scan still open now was cut off (laptop slept or lost
            # its connection before finishing). Drop it, or it would hold off the next scan for hours.
            con.execute("DELETE FROM scans WHERE finished IS NULL")
            con.commit()
        scan = laptop and (requested or scheduler.due(con))
        return {
            "laptop": laptop, "scan": scan, "manual": requested,
            "fields": os.environ.get("FIELDS", ""), "region": os.environ.get("REGION", ""),
            "queries": cfg["queries"], "cities": cfg["cities"], "sites": cfg["sites"], "results": cfg["results"],
            "days": scheduler.lookback_days(con, cfg, requested), "full": cfg["full_descriptions"],
            "pause": cfg["laptop_pause_seconds"], "retries": int(cfg["retries"]),
            "retry_wait": cfg["laptop_retry_wait_minutes"] * 60,
            "linkedin_full": bool(cfg["laptop_linkedin_descriptions"]),
            "descriptions": laptop and cfg["enabled"] and cfg["full_descriptions"] and "linkedin" in cfg["sites"],
        }
    finally:
        con.close()


@router.post("/scan/start")
def scan_start(request: Request):
    _auth(request)
    con = store.connect()
    try:
        store.set_kv(con, "scan_requested", None)
        store.set_kv(con, "scan_stop", None)
        scan_id = con.execute("INSERT INTO scans (started) VALUES (?)", (store.now(),)).lastrowid
        con.commit()
        _seen(con)
    finally:
        con.close()
    scheduler.state.update(running=True, message="laptop: starting", progress=0.0)
    return {"scan_id": scan_id}


def _clean_jobs(raw) -> pd.DataFrame:
    if not isinstance(raw, list) or len(raw) > MAX_JOBS:
        raise HTTPException(400, f"jobs must be a list of at most {MAX_JOBS}")
    rows = []
    for j in raw:
        if not isinstance(j, dict) or not str(j.get("job_url") or "").startswith(("http://", "https://")):
            continue
        row = {}
        for c in store.COLS:
            v = j.get(c)
            if v is not None and not isinstance(v, (str, int, float, bool)):
                v = str(v)
            if isinstance(v, str):
                v = v[:MAX_DESC] if c == "description" else v[:TEXT_CAP]
            row[c] = v
        rows.append(row)
    return pd.DataFrame(rows, columns=store.COLS)


@router.post("/scan/{scan_id}/jobs")
async def scan_jobs(scan_id: int, request: Request):
    _auth(request)
    df = _clean_jobs((await _json(request)).get("jobs"))
    con = store.connect()
    try:
        added = store.upsert(con, df) if len(df) else 0
        _seen(con)
    finally:
        con.close()
    return {"added": added}


@router.post("/scan/{scan_id}/progress")
async def scan_progress(scan_id: int, request: Request):
    _auth(request)
    body = await _json(request)
    try:
        frac = min(1.0, max(0.0, float(body.get("progress") or 0)))
    except (TypeError, ValueError):
        frac = 0.0
    scheduler.state.update(running=True, message=f"laptop: {str(body.get('message') or '')[:200]}", progress=frac)
    con = store.connect()
    try:
        stop = bool(store.get_kv(con, "scan_stop"))
    finally:
        con.close()
    return {"ok": True, "stop": stop}


@router.post("/scan/{scan_id}/finish")
async def scan_finish(scan_id: int, request: Request):
    _auth(request)
    body = await _json(request)
    errors = [str(e)[:500] for e in (body.get("errors") or [])][:200]
    con = store.connect()
    try:
        done = con.execute("UPDATE scans SET finished=?, added=?, seen=?, errors=? WHERE id=? AND finished IS NULL",
                           (store.now(), int(body.get("added") or 0), int(body.get("seen") or 0),
                            "\n".join(errors) or None, scan_id)).rowcount
        con.commit()
        if done:  # board health and resume similarity, as for a scan on this server
            scheduler.after_scan(con, {"failed": body.get("failed") if isinstance(body.get("failed"), dict) else {},
                                       "boards": _boards(body.get("boards")), "stopped": bool(body.get("stopped")),
                                       "searches": _counts(body.get("searches"))})
        store.set_kv(con, "scan_stop", None)
        _seen(con)
    finally:
        con.close()
    _idle()
    return {"ok": True}


def _counts(raw) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    return {str(k)[:40]: int(v) for k, v in list(raw.items())[:50] if isinstance(v, (int, float))}


def _boards(raw) -> dict[str, list[int]]:
    if not isinstance(raw, dict):
        return {}
    return {str(k)[:40]: [int(v[0]), int(v[1])] for k, v in list(raw.items())[:50]
            if isinstance(v, list) and len(v) == 2 and all(isinstance(x, (int, float)) for x in v)}


@router.post("/known")
async def known(request: Request):
    """Which of these job URLs already have a description here, so the laptop doesn't fetch their pages."""
    _auth(request)
    urls = (await _json(request)).get("urls")
    if not isinstance(urls, list) or len(urls) > 500:
        raise HTTPException(400, "urls must be a list of at most 500")
    con = store.connect()
    try:
        return {"urls": sorted(store.described(con, [u for u in urls if isinstance(u, str)]))}
    finally:
        con.close()


@router.get("/descriptions/pending")
def descriptions_pending(request: Request, limit: int = 10):
    _auth(request)
    con = store.connect()
    try:
        _seen(con)
        return {"urls": pending(con, max(1, min(limit, 50)))}
    finally:
        con.close()


@router.post("/descriptions")
async def descriptions(request: Request):
    """Results of a description round: [{url, description}], description null for a page that had none."""
    _auth(request)
    items = (await _json(request)).get("items")
    if not isinstance(items, list) or len(items) > 50:
        raise HTTPException(400, "items must be a list of at most 50")
    con = store.connect()
    try:
        filled = 0
        for it in items:
            if isinstance(it, dict) and isinstance(it.get("url"), str):
                desc = it.get("description")
                filled += store.set_description(con, it["url"], desc[:MAX_DESC] if isinstance(desc, str) else None)
        _seen(con)
    finally:
        con.close()
    return {"filled": filled}
