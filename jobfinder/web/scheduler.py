"""Background scanner: wakes every minute, runs a scan when one is due."""
import asyncio
import logging
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .. import health, matching, packs, settings, similarity, sinks, store
from ..descriptions import pending, refetch
from ..proxies import live as live_proxies
from ..scan import run_scan

log = logging.getLogger("jobfinder.scheduler")
_lock = threading.Lock()
state = {"running": False, "message": "idle", "progress": 0.0}


def get_config(con) -> dict:
    return {**settings.DEFAULT_SCAN, **packs.active().scan_defaults(), **(store.get_kv(con, "scan_config", {}) or {})}


def configured(con) -> bool:
    """False on a fresh install until the scan settings are saved once, so nothing is scraped
    with defaults the user never chose. Installs that already have scans count as configured."""
    return store.get_kv(con, "scan_config") is not None or store.last_scan(con) is not None


def _parse(ts):
    return datetime.fromisoformat(ts) if ts else None


def lookback_days(con, cfg: dict, manual: bool) -> float:
    """A manual scan looks back the full `days`; a scheduled one only since the last scan, plus slack."""
    last = store.last_scan(con)
    days = cfg["days"]
    if not manual and last and last["finished"]:
        hours = (datetime.now(timezone.utc) - _parse(last["finished"])).total_seconds() / 3600
        days = min(days, max(hours + 2, 6) / 24)
    return days


def laptop_mode(cfg: dict) -> bool:
    return cfg.get("scanner") == "laptop" and bool(settings.WORKER_TOKEN)


stop_event = threading.Event()  # set by Stop on the Scan page: the scan ends after the search in hand


def after_scan(con, res: dict) -> None:
    """After any scan, this server's or the laptop's: board health (alerts), then resume similarity for the new jobs
    so the queue is ready when you look."""
    health.record(con, res, full_scan=True, final=True, searches=res.get("searches"))
    try:
        similarity.refresh(con)
    except Exception:
        log.exception("resume similarity failed")


def run_now(manual: bool = False) -> bool:
    """Run one scan synchronously. Returns False if one is already running. Refused searches are retried inside
    the scan after a wait (Stop cuts the wait short); with scans hours apart, nothing else needs the lock then."""
    if not _lock.acquire(blocking=False):
        return False
    stop_event.clear()
    con = store.connect()
    try:
        cfg = get_config(con)
        days = lookback_days(con, cfg, manual)
        state.update(running=True, message="starting", progress=0.0)
        res = run_scan(cfg["queries"], cfg["cities"], cfg["sites"], cfg["results"], days,
                       cfg["full_descriptions"], pause=cfg["pause_seconds"], retries=int(cfg["retries"]),
                       retry_wait=cfg["retry_wait_minutes"] * 60,
                       progress=lambda msg, f: state.update(message=msg, progress=f),
                       sleep=stop_event.wait, stop=stop_event)
        after_scan(con, res)
        log.info("scan done: %s", {k: v for k, v in res.items() if k not in ("errors", "failed")})
        return True
    except Exception as e:
        log.exception("scan crashed")
        try:
            health.crashed(con, e)
        except Exception:
            log.exception("could not record the crash")
        return True
    finally:
        state.update(running=False, message="idle", progress=0.0)
        con.close()
        _lock.release()


def request_stop(con) -> str:
    """Stop the scan in progress, here or on the laptop."""
    if laptop_mode(get_config(con)):
        store.set_kv(con, "scan_stop", True)  # the laptop hears it on its next progress report (at least once a minute)
        store.set_kv(con, "scan_requested", None)
    if state["running"]:
        stop_event.set()
        return "Stopping after the search in hand."
    return "Nothing is running."


REFETCH_EVERY_MIN = 15  # LinkedIn descriptions trickle in between scans, never right after one
REFETCH_BATCH = 10


def refetch_round() -> dict | None:
    """One small round of fetching missing LinkedIn descriptions. Shares the scan lock: a scan and a round
    never run together, since both draw on the same LinkedIn allowance."""
    if not _lock.acquire(blocking=False):
        return None
    con = store.connect()
    try:
        cfg = get_config(con)
        if laptop_mode(cfg) or not (cfg["enabled"] and cfg["full_descriptions"] and "linkedin" in cfg["sites"]) \
                or not pending(con, 1):
            return None
        state.update(running=True, message="fetching missing descriptions", progress=0.0)
        stop_event.clear()
        res = refetch(con, limit=REFETCH_BATCH, proxies=live_proxies(), stop=stop_event,
                      progress=lambda msg, f: state.update(message=msg, progress=f))
        log.info("description refetch: %s", res)
        return res
    finally:
        state.update(running=False, message="idle", progress=0.0)
        con.close()
        _lock.release()


async def refetch_loop():
    await asyncio.sleep(120)
    while True:
        try:
            await asyncio.to_thread(refetch_round)
        except Exception:
            log.exception("description refetch round failed")
        await asyncio.sleep(REFETCH_EVERY_MIN * 60)


SLOT_GRACE_MIN = 30  # a scheduled scan may start this late (Sift busy or just restarted), never later


def parse_times(text) -> list[str]:
    """"6:00, 18:30" (or a list of such) -> ["06:00", "18:30"]; anything that isn't a valid HH:MM is dropped."""
    if isinstance(text, (list, tuple)):
        text = ",".join(map(str, text))
    out = set()
    for t in str(text or "").replace(" ", ",").split(","):
        try:
            h, m = map(int, t.strip().split(":"))
        except ValueError:
            continue
        if 0 <= h < 24 and 0 <= m < 60:
            out.add(f"{h:02d}:{m:02d}")
    return sorted(out)


def latest_slot(now: datetime, times: list[str]) -> datetime | None:
    """The most recent scheduled time at or before `now` (today's, else yesterday's)."""
    slots = []
    for t in times:
        h, m = map(int, t.split(":"))
        for days_back in (0, 1):
            slot = (now - timedelta(days=days_back)).replace(hour=h, minute=m, second=0, microsecond=0)
            if slot <= now:
                slots.append(slot)
    return max(slots, default=None)


def due(con, now: datetime | None = None) -> bool:
    cfg = get_config(con)
    if not cfg["enabled"] or not configured(con):
        return False
    now = now or datetime.now(ZoneInfo(reminder_tz()))
    last = store.last_scan(con)
    if last and not last["finished"]:  # crashed mid-scan; retries can keep a healthy one going for hours
        return (now - _parse(last["started"])).total_seconds() > 8 * 3600
    times = parse_times(cfg.get("scan_times"))
    if times:  # fixed times of day only: never on startup, never to catch up a slot missed by more than the grace
        slot = latest_slot(now, times)
        if slot is None or now - slot > timedelta(minutes=SLOT_GRACE_MIN):
            return False
        return not last or slot > _parse(last["started"])
    if not last:
        return True
    return (now - _parse(last["finished"])).total_seconds() >= cfg["interval_hours"] * 3600


async def loop():
    await asyncio.sleep(10)
    while True:
        try:
            con = store.connect()
            try:
                go = not laptop_mode(get_config(con)) and due(con) and not state["running"]
            finally:
                con.close()
            await asyncio.to_thread(store.backup)  # no-op once today's copy exists
            if go:
                await asyncio.to_thread(run_now)
        except Exception:
            log.exception("scheduler tick failed")
        await asyncio.sleep(60)


def due_slots(now: datetime, sent: dict, times: list[str], grace_min: int = 10) -> list[str]:
    """Reminder times that have just passed (within the grace window) and haven't fired today."""
    out = []
    for t in times:
        try:
            h, m = map(int, t.split(":"))
            slot = now.replace(hour=h, minute=m, second=0, microsecond=0)
        except ValueError:
            continue
        if slot <= now < slot + timedelta(minutes=grace_min) and sent.get(t) != now.date().isoformat():
            out.append(t)
    return out


def send_reminders(con, now: datetime) -> list[str]:
    """Twice-daily digest: jobs waiting to be applied to, jobs waiting in the swipe queue, and applications quiet
    long enough to follow up. Stays quiet when all are zero."""
    sent = store.get_kv(con, "reminders_sent", {}) or {}
    slots = due_slots(now, sent, settings.REMINDER_TIMES)
    if not slots:
        return []
    counts = {"saved": store.counts(con)["saved"],
              "queue": len(matching.ranked(store.load(con, "new", description=False), matching.Profile(con))),
              "follow_up": len(store.follow_ups(con))}
    anything = any(counts.values())
    for t in slots:
        sent[t] = now.date().isoformat()
        if anything:
            sinks.notify("reminder", counts)
    store.set_kv(con, "reminders_sent", sent)
    return slots if anything else []


def reminder_tz() -> str:
    return settings.REMINDER_TZ or packs.active().region.timezone


async def reminder_loop():
    """Runs apart from the scan loop so a long scan can't make it miss a slot."""
    try:
        tz = ZoneInfo(reminder_tz())
    except Exception:
        log.error("bad REMINDER_TZ %r; reminders disabled", reminder_tz())
        return
    while True:
        try:
            if sinks.active_sinks():
                con = store.connect()
                try:
                    send_reminders(con, datetime.now(tz))
                finally:
                    con.close()
        except Exception:
            log.exception("reminder tick failed")
        await asyncio.sleep(30)
