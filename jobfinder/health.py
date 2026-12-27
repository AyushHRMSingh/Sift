"""Board health: notice when a job board quietly stops working, and say so once.

A scraper rarely fails loudly. When a board changes its pages the parser just finds nothing, and when a board's
location format changes the city filter drops every job; both look like a quiet day. So each full scan records, per
board, how many jobs the board returned and how many passed the filter, and these rules raise an alert:

- empty:    the board returned nothing, though it usually returns a fair number;
- filtered: the board returned jobs, but none passed the filter, several scans in a row;
- refused:  most of the board's searches were still refused after every retry;
- crash:    the scan itself crashed.

An alert is sent once (to Discord, or any sink with push_alert) and shown on the Scan page until the board is fine
again, which sends one short all-clear.
"""
import logging
import statistics

from . import sinks, store

log = logging.getLogger("jobfinder.health")
HISTORY = 6          # full scans remembered per board
MIN_HISTORY = 3      # scans of history needed before "it usually returns jobs" means anything
USUAL_MIN = 5        # a board whose usual haul is below this is too thin to call empty
FILTERED_RUNS = 3    # scans in a row with jobs returned and none kept
REFUSED_SHARE = 0.5  # share of a board's searches still refused after the last retry

NAMES = {"linkedin": "LinkedIn", "indeed": "Indeed", "naukri": "Naukri", "wellfound": "Wellfound",
         "google": "Google Jobs", "glassdoor": "Glassdoor", "zip_recruiter": "ZipRecruiter"}


def name(board: str) -> str:
    return NAMES.get(board, board.title())


def alerts(con) -> dict[str, str]:
    """Alerts in force: key -> message."""
    return store.get_kv(con, "board_alerts", {}) or {}


def _raise(con, active: dict, key: str, text: str) -> None:
    if key in active:
        return
    active[key] = text
    log.warning("alert: %s", text)
    sinks.notify("alert", text)


def _clear(con, active: dict, key: str, text: str | None = None) -> None:
    if active.pop(key, None) is not None and text:
        log.info("all clear: %s", text)
        sinks.notify("alert", text)


def _failed_by_board(failed: dict) -> dict[str, int]:
    out: dict[str, int] = {}
    for t, c, boards in failed.get("others", []):
        for b in boards:
            out[b] = out.get(b, 0) + 1
    for group in ("wellfound", "linkedin"):
        if failed.get(group):
            out[group] = out.get(group, 0) + len(failed[group])
    return out


def record(con, res: dict, full_scan: bool, final: bool, searches: dict[str, int] | None = None) -> dict[str, str]:
    """Update board history and alerts after a scan pass.

    `full_scan`: this pass ran every search (not a retry), so its counts say how the board is doing.
    `final`: no retry follows, so what is still refused stays refused.
    `searches`: searches per board in the full scan (for the refused share); defaults to this pass's.
    Returns the alerts now in force."""
    active = alerts(con)
    boards = res.get("boards") or {}
    failed = _failed_by_board(res.get("failed") or {})
    searches = searches or res.get("searches") or {}
    if full_scan and not res.get("stopped"):
        history = store.get_kv(con, "board_history", {}) or {}
        for board, (raw, kept) in boards.items():
            if failed.get(board, 0) >= searches.get(board, 1):
                continue  # every search refused: says nothing about what the board has
            past = history.get(board, [])
            history[board] = (past + [[raw, kept]])[-HISTORY:]
            usual = statistics.median(k for _, k in past) if len(past) >= MIN_HISTORY else 0
            if raw == 0 and usual >= USUAL_MIN:
                _raise(con, active, f"empty:{board}",
                       f"{name(board)} returned no jobs this scan (it usually brings about {usual:.0f}). "
                       "It may have changed its pages or be blocking quietly.")
            elif raw:
                _clear(con, active, f"empty:{board}", f"{name(board)} is returning jobs again.")
            runs = history[board][-FILTERED_RUNS:]
            if len(runs) == FILTERED_RUNS and all(r > 0 and k == 0 for r, k in runs):
                _raise(con, active, f"filtered:{board}",
                       f"{name(board)} sent {raw} jobs but none passed the city and title filter, "
                       f"{FILTERED_RUNS} scans in a row. The filter may not understand how it writes locations.")
            elif kept:
                _clear(con, active, f"filtered:{board}", f"{name(board)} jobs are getting through the filter again.")
        store.set_kv(con, "board_history", history)
    if final and not res.get("stopped"):
        for board in set(searches) | set(failed):
            n, bad = searches.get(board, 0), failed.get(board, 0)
            if n and bad / n >= REFUSED_SHARE:
                _raise(con, active, f"refused:{board}",
                       f"{name(board)} still refused {bad} of {n} searches after every retry.")
            elif not bad:
                _clear(con, active, f"refused:{board}", f"{name(board)} is answering searches again.")
    if not res.get("stopped"):
        _clear(con, active, "crash", "Scans are running normally again.")
    store.set_kv(con, "board_alerts", active)
    return active


def crashed(con, error: BaseException) -> None:
    active = alerts(con)
    _raise(con, active, "crash", f"A scan crashed: {type(error).__name__}: {str(error)[:300]}")
    store.set_kv(con, "board_alerts", active)


def dismiss(con, key: str) -> None:
    active = alerts(con)
    active.pop(key, None)
    store.set_kv(con, "board_alerts", active)
