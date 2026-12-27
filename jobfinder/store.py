import json
import re
import sqlite3
from datetime import datetime, timezone

import pandas as pd
from pathlib import Path

from . import settings
from .experience import job_years

DB_PATH = settings.DATA_DIR / "jobs.db"
COLS = ["job_url", "title", "company", "location", "site", "date_posted", "job_type", "job_level",
        "min_amount", "max_amount", "currency", "interval", "description", "search_city", "search_term",
        "apply_url", "apply_mode", "applicants", "reposted"]
COL_TYPES = {"applicants": "INTEGER", "reposted": "INTEGER"}
# new/saved/research/rejected: your call while swiping ("rejected" = you passed).
# applied -> interviewing -> offer | closed: how it went after you applied ("closed" = they said no or went quiet).
STATUSES = ("new", "saved", "research", "applied", "interviewing", "offer", "closed", "rejected")
PIPELINE = ("applied", "interviewing", "offer", "closed")
FOLLOW_UP_DAYS = 7  # an application quiet for this long gets a follow-up nudge
MIN_DESC = 50  # shorter descriptions are stubs and are left out of skill statistics

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS jobs (
    {', '.join(f'{c} {COL_TYPES.get(c, "TEXT")}' for c in COLS if c != 'job_url')},
    job_url TEXT PRIMARY KEY,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new'
);
CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started TEXT NOT NULL, finished TEXT, added INTEGER DEFAULT 0, seen INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS profile (id INTEGER PRIMARY KEY CHECK (id=1), resume_text TEXT, skills TEXT);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""
# columns added after the first version; ALTERed in if missing
MIGRATIONS = {"jobs": {"skills": "TEXT", "exp_min": "REAL", "exp_max": "REAL", "swiped_at": "TEXT", "notified": "TEXT", "dupkey": "TEXT",
                       "interval": "TEXT", "desc_tries": "INTEGER", "apply_url": "TEXT", "apply_mode": "TEXT",
                       "applicants": "INTEGER", "reposted": "INTEGER", "applied_at": "TEXT", "stage_at": "TEXT",
                       "followed_up_at": "TEXT", "skill_weights": "TEXT", "est_min": "REAL", "est_max": "REAL",
                       "resume_sim": "REAL"},
              "scans": {"errors": "TEXT"}}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _migrate_legacy() -> None:
    legacy = settings.ROOT / "jobs.db"
    if legacy.exists() and not DB_PATH.exists():
        legacy.rename(DB_PATH)


def connect() -> sqlite3.Connection:
    _migrate_legacy()
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    for table, cols in MIGRATIONS.items():
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for name, typ in cols.items():
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")
    con.execute("CREATE INDEX IF NOT EXISTS idx_jobs_dupkey ON jobs(dupkey)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status)")
    con.commit()
    return con


def dupkey(company, title, city) -> str:
    """Same job posted on several boards shares company + title + city."""
    norm = lambda v: re.sub(r"[^a-z0-9]+", "", (v or "").lower())
    return f"{norm(company)}|{norm(title)}|{norm(city)}"


# Bump when what _derived computes changes, so every stored job is recomputed once.
DERIVED_VERSION = "2"
DERIVED_COLS = ("skills", "skill_weights", "exp_min", "exp_max", "est_min", "est_max", "resume_sim")


def _derived(title, description) -> dict:
    """What Sift works out from a posting's text: skills (with how much each matters), experience asked for, pay
    stated in the description. resume_sim is reset so the resume similarity is recomputed (see similarity.py)."""
    from .salary import from_text
    from .skills import weigh
    lo, hi = job_years(f"{title or ''} {description or ''}")
    weights = weigh(title, description)
    est_lo, est_hi = from_text(description)
    return {"skills": json.dumps(sorted(weights)), "skill_weights": json.dumps(weights, sort_keys=True),
            "exp_min": lo, "exp_max": hi, "est_min": est_lo, "est_max": est_hi, "resume_sim": None}


def _set_derived(con: sqlite3.Connection, url: str, title, description, extra: dict | None = None) -> None:
    d = {**_derived(title, description), **(extra or {})}
    con.execute(f"UPDATE jobs SET {', '.join(f'{k}=?' for k in d)} WHERE job_url=?", (*d.values(), url))


def backfill(con: sqlite3.Connection) -> int:
    """Compute skills/experience for new rows, and recompute everything when the skill dictionary changed."""
    from . import packs
    version = f"{packs.active().version}:{DERIVED_VERSION}"
    if get_kv(con, "skills_version") != version:
        con.execute("UPDATE jobs SET skills=NULL")
        set_kv(con, "skills_version", version)
    for url, company, title, city in con.execute(
            "SELECT job_url, company, title, search_city FROM jobs WHERE dupkey IS NULL").fetchall():
        con.execute("UPDATE jobs SET dupkey=? WHERE job_url=?", (dupkey(company, title, city), url))
    rows = con.execute("SELECT job_url, title, description FROM jobs WHERE skills IS NULL").fetchall()
    for url, title, desc in rows:
        _set_derived(con, url, title, desc)
    con.commit()
    return len(rows)


PAY_COLS = ("min_amount", "max_amount", "currency", "interval")


def _fill_pay(con: sqlite3.Connection, url: str, rec: dict) -> None:
    """Give a stored job the salary from this sighting if it has none yet (boards differ in what they show)."""
    if rec.get("min_amount") is None and rec.get("max_amount") is None:
        return
    con.execute(f"UPDATE jobs SET {', '.join(f'{c}=?' for c in PAY_COLS)} "
                "WHERE job_url=? AND min_amount IS NULL AND max_amount IS NULL",
                (*(rec.get(c) for c in PAY_COLS), url))


META_COLS = ("apply_url", "apply_mode", "applicants", "reposted")


def _fill_meta(con: sqlite3.Connection, url: str, rec: dict) -> None:
    """Posting facts from this sighting: the applicant count and repost flag are refreshed (they change), the apply
    link and mode only filled in when missing."""
    if rec.get("applicants") is not None or rec.get("reposted") is not None:
        con.execute("UPDATE jobs SET applicants=COALESCE(?, applicants), reposted=COALESCE(?, reposted) WHERE job_url=?",
                    (rec.get("applicants"), rec.get("reposted"), url))
    if rec.get("job_type") or rec.get("job_level"):  # a job page fetched after the search sighting
        con.execute("UPDATE jobs SET job_type=COALESCE(job_type, ?), job_level=COALESCE(job_level, ?) WHERE job_url=?",
                    (rec.get("job_type"), rec.get("job_level"), url))
    if rec.get("apply_url") or rec.get("apply_mode"):
        con.execute("UPDATE jobs SET apply_url=COALESCE(apply_url, ?), apply_mode=COALESCE(apply_mode, ?) WHERE job_url=?",
                    (rec.get("apply_url"), rec.get("apply_mode"), url))


def upsert(con: sqlite3.Connection, df: pd.DataFrame) -> int:
    """Insert new jobs, refresh last_seen on known ones. Returns number of new jobs."""
    ts, added = now(), 0
    for rec in df.reindex(columns=COLS).astype(object).where(df.notna(), None).to_dict("records"):
        if not rec["job_url"]:
            continue
        rec = {k: (None if v is None else str(v)) for k, v in rec.items()}
        for k in ("applicants", "reposted"):
            rec[k] = _int(rec[k])
        cur = con.execute("UPDATE jobs SET last_seen=? WHERE job_url=?", (ts, rec["job_url"]))
        if cur.rowcount == 0:
            key = dupkey(rec["company"], rec["title"], rec["search_city"])
            twin = con.execute("SELECT job_url, LENGTH(COALESCE(description,'')) FROM jobs WHERE dupkey=?", (key,)).fetchone()
            if twin:  # same job from another board: keep one row, prefer the fuller description
                con.execute("UPDATE jobs SET last_seen=? WHERE job_url=?", (ts, twin[0]))
                _fill_pay(con, twin[0], rec)
                _fill_meta(con, twin[0], rec)
                if len(rec.get("description") or "") > twin[1]:
                    _set_derived(con, twin[0], rec["title"], rec["description"], {"description": rec["description"]})
                continue
            d = _derived(rec["title"], rec["description"])
            con.execute(f"INSERT INTO jobs ({', '.join(COLS)}, first_seen, last_seen, dupkey, {', '.join(d)}) "
                        f"VALUES ({', '.join('?' * (len(COLS) + 3 + len(d)))})", [*rec.values(), ts, ts, key, *d.values()])
            added += 1
            continue
        _fill_pay(con, rec["job_url"], rec)
        _fill_meta(con, rec["job_url"], rec)
        if rec.get("description"):
            had = con.execute("SELECT COALESCE(description,'') FROM jobs WHERE job_url=?", (rec["job_url"],)).fetchone()[0]
            if not had:
                _set_derived(con, rec["job_url"], rec["title"], rec["description"], {"description": rec["description"]})
    con.commit()
    return added


def _int(v) -> int | None:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def described(con: sqlite3.Connection, urls: list[str]) -> set[str]:
    """Which of these jobs are already stored with a real description (no need to fetch their page again)."""
    urls = list(urls)
    return {r[0] for i in range(0, len(urls), 500) for r in con.execute(
        f"SELECT job_url FROM jobs WHERE LENGTH(COALESCE(description,'')) > {MIN_DESC} "
        f"AND job_url IN ({','.join('?' * len(urls[i:i + 500]))})", urls[i:i + 500])}


def set_description(con: sqlite3.Connection, url: str, description: str | None) -> bool:
    """Store a late-fetched description and recompute skills/experience from it.
    A miss counts as a try, so a job that never yields one is eventually shown as it is."""
    if not description or len(description) <= MIN_DESC:
        con.execute("UPDATE jobs SET desc_tries=COALESCE(desc_tries,0)+1 WHERE job_url=?", (url,))
        con.commit()
        return False
    title = con.execute("SELECT title FROM jobs WHERE job_url=?", (url,)).fetchone()
    if not title:
        return False
    _set_derived(con, url, title[0], description, {"description": description})
    con.execute("UPDATE jobs SET desc_tries=COALESCE(desc_tries,0)+1 WHERE job_url=?", (url,))
    con.commit()
    return True


def load(con: sqlite3.Connection, status=None, description: bool = True) -> pd.DataFrame:
    """Jobs as a DataFrame with `skills` as a list and `has_desc` (a real description was captured).
    Skip descriptions unless you need the text: they are most of the database."""
    cols = "*" if description else ", ".join(c for c in COLS if c != "description") + \
        ", first_seen, last_seen, status, swiped_at, notified, dupkey, desc_tries, applied_at, stage_at, " \
        "followed_up_at, " + ", ".join(DERIVED_COLS)
    cols += f", LENGTH(COALESCE(description, '')) > {MIN_DESC} AS has_desc"
    where, args = "", []
    if status:
        statuses = [status] if isinstance(status, str) else list(status)
        where = f"WHERE status IN ({', '.join('?' * len(statuses))})"
        args = statuses
    df = pd.read_sql(f"SELECT {cols} FROM jobs {where}", con, params=args)
    df["date_posted"] = pd.to_datetime(df["date_posted"], format="mixed", errors="coerce")
    df["skills"] = df["skills"].map(lambda s: json.loads(s) if s else [])
    df["skill_weights"] = df["skill_weights"].map(lambda s: json.loads(s) if s else {})
    return df


def get_jobs(con: sqlite3.Connection, urls: list[str]) -> dict[str, dict]:
    """Full rows for these urls in one query, keyed by url."""
    if not urls:
        return {}
    cur = con.execute(f"SELECT * FROM jobs WHERE job_url IN ({', '.join('?' * len(urls))})", list(urls))
    cols = [d[0] for d in cur.description]
    out = {}
    for row in cur.fetchall():
        job = dict(zip(cols, row))
        job["skills"] = json.loads(job["skills"]) if job.get("skills") else []
        job["skill_weights"] = json.loads(job["skill_weights"]) if job.get("skill_weights") else {}
        out[job["job_url"]] = job
    return out


def get_job(con: sqlite3.Connection, url: str) -> dict | None:
    return get_jobs(con, [url]).get(url)


def set_status(con: sqlite3.Connection, url: str, status: str, swipe: bool = False) -> None:
    """Move a job. The first move into the pipeline records when you applied; every move records when."""
    if status not in STATUSES:
        raise ValueError(status)
    ts = now()
    applied = ts if status in PIPELINE else None
    con.execute("UPDATE jobs SET status=?, swiped_at=?, stage_at=?, applied_at=COALESCE(applied_at, ?) WHERE job_url=?",
                (status, ts if swipe else None, ts, applied, url))
    con.commit()


def followed_up(con: sqlite3.Connection, url: str) -> None:
    """You chased this application: no nudge for another FOLLOW_UP_DAYS."""
    con.execute("UPDATE jobs SET followed_up_at=? WHERE job_url=?", (now(), url))
    con.commit()


def follow_ups(con: sqlite3.Connection, at: datetime | None = None) -> list[str]:
    """Applications (applied or interviewing) quiet for FOLLOW_UP_DAYS: no stage change and no follow-up since."""
    cutoff = ((at or datetime.now(timezone.utc)) - pd.Timedelta(days=FOLLOW_UP_DAYS)).isoformat()
    return [r[0] for r in con.execute(
        "SELECT job_url FROM jobs WHERE status IN ('applied', 'interviewing') AND COALESCE(stage_at, applied_at) < ? "
        "AND (followed_up_at IS NULL OR followed_up_at < ?) ORDER BY COALESCE(stage_at, applied_at)", (cutoff, cutoff))]


def _company(name) -> str:
    return re.sub(r"[^a-z0-9]+", "", re.sub(r"\b(pvt|private|ltd|limited|inc|llp|technologies|solutions)\b", "",
                                             str(name or "").lower()))


def applied_companies(con: sqlite3.Connection, days: int = 60) -> dict[str, dict]:
    """Companies you applied to lately: normalised name -> {"n": applications, "last": latest applied_at}.
    Applying to many roles at one company in a short time reads as spray-and-pray; the UI warns before you do."""
    cutoff = (datetime.now(timezone.utc) - pd.Timedelta(days=days)).isoformat()
    out: dict[str, dict] = {}
    for company, at in con.execute("SELECT company, applied_at FROM jobs WHERE applied_at >= ?", (cutoff,)):
        key = _company(company)
        if key:
            e = out.setdefault(key, {"n": 0, "last": at})
            e["n"] += 1
            e["last"] = max(e["last"], at)
    return out


def company_note(history: dict[str, dict], company, exclude_self: bool = False) -> dict | None:
    """{"n", "days"} for the company of a job if you applied there lately, else None."""
    e = history.get(_company(company))
    if not e or (exclude_self and e["n"] <= 1):
        return None
    days = (datetime.now(timezone.utc) - datetime.fromisoformat(e["last"])).days
    return {"n": e["n"] - (1 if exclude_self else 0), "days": days}


def blocked_companies(con: sqlite3.Connection) -> list[str]:
    """Companies whose jobs never reach the swipe queue, as you typed them."""
    return get_kv(con, "blocked_companies", []) or []


def set_blocked_companies(con: sqlite3.Connection, names) -> list[str]:
    """Store the blocklist, dropping blanks and names that normalise to one already listed."""
    seen, out = set(), []
    for name in names:
        name, key = str(name or "").strip(), _company(name)
        if key and key not in seen:
            seen.add(key)
            out.append(name)
    set_kv(con, "blocked_companies", out)
    return out


def blocked_terms(con: sqlite3.Connection) -> list[str]:
    """Words (usually skills, like "Java" or ".NET") that hide a job when its title names them."""
    return get_kv(con, "blocked_title_terms", []) or []


def set_blocked_terms(con: sqlite3.Connection, terms) -> list[str]:
    """Store the title blocklist: blanks and repeats (case ignored) dropped, at most 60 characters each."""
    seen, out = set(), []
    for term in terms:
        term = str(term or "").strip()[:60]
        if term and term.lower() not in seen:
            seen.add(term.lower())
            out.append(term)
    set_kv(con, "blocked_title_terms", out)
    return out


def blocked_mask(df: pd.DataFrame, names) -> pd.Series:
    """True for jobs at a blocked company. Names match after normalising ("Acme Pvt Ltd" = "acme")."""
    keys = {k for k in map(_company, names) if k}
    if not keys or not len(df):
        return pd.Series(False, index=df.index)
    return df["company"].map(_company).isin(keys)


def undo_last_swipe(con: sqlite3.Connection) -> str | None:
    row = con.execute("SELECT job_url FROM jobs WHERE swiped_at IS NOT NULL ORDER BY swiped_at DESC, rowid DESC LIMIT 1").fetchone()
    if row:
        con.execute("UPDATE jobs SET status='new', swiped_at=NULL WHERE job_url=?", (row[0],))
        con.commit()
    return row[0] if row else None


def counts(con: sqlite3.Connection) -> dict:
    """Jobs per status. Jobs hidden by a blocked company or a blocked title word don't count, except ones you
    already applied to (PIPELINE)."""
    from .skills import term_pattern
    out = {s: 0 for s in STATUSES}
    keys = {k for k in map(_company, blocked_companies(con)) if k}
    rx = term_pattern(blocked_terms(con))
    if not keys and rx is None:
        out.update(dict(con.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status")))
        return out
    for status, company, title, n in con.execute(
            "SELECT status, company, title, COUNT(*) FROM jobs GROUP BY status, company, title"):
        if status in PIPELINE or (_company(company) not in keys and not (rx and rx.search(title or ""))):
            out[status] = out.get(status, 0) + n
    return out


def last_scan(con: sqlite3.Connection) -> dict | None:
    cur = con.execute("SELECT id, started, finished, added, seen, errors FROM scans ORDER BY id DESC LIMIT 1")
    row = cur.fetchone()
    return dict(zip([d[0] for d in cur.description], row)) if row else None


def recent_scans(con: sqlite3.Connection, n: int = 10) -> list[dict]:
    cur = con.execute("SELECT id, started, finished, added, seen, errors FROM scans ORDER BY id DESC LIMIT ?", (n,))
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def save_profile(con: sqlite3.Connection, resume_text: str, skills: list[str]) -> None:
    con.execute("INSERT OR REPLACE INTO profile (id, resume_text, skills) VALUES (1, ?, ?)",
                (resume_text, json.dumps(sorted(skills))))
    con.commit()


def load_profile(con: sqlite3.Connection) -> tuple[str, list[str]]:
    row = con.execute("SELECT resume_text, skills FROM profile WHERE id=1").fetchone()
    return (row[0], json.loads(row[1])) if row else ("", [])


def get_kv(con: sqlite3.Connection, key: str, default=None):
    row = con.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def set_kv(con: sqlite3.Connection, key: str, value) -> None:
    con.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (key, json.dumps(value)))
    con.commit()


_STATUS_RANK = {"offer": 0, "interviewing": 0, "applied": 0, "closed": 0, "saved": 1, "research": 1, "rejected": 2, "new": 3}


def merge_duplicates(con: sqlite3.Connection) -> int:
    """One-off cleanup of existing twins. Keeps the row you acted on, else the one with the fullest description."""
    groups = con.execute("SELECT dupkey FROM jobs WHERE dupkey IS NOT NULL GROUP BY dupkey HAVING COUNT(*) > 1").fetchall()
    if not groups:
        return 0
    backup(tag="pre-dedupe")
    removed = 0
    for (key,) in groups:
        rows = con.execute("SELECT job_url, status, LENGTH(COALESCE(description,'')), first_seen FROM jobs WHERE dupkey=?", (key,)).fetchall()
        rows.sort(key=lambda r: (_STATUS_RANK.get(r[1], 9), -r[2], r[3]))
        for r in rows[1:]:
            con.execute("DELETE FROM jobs WHERE job_url=?", (r[0],))
            removed += 1
    con.commit()
    return removed


def backup(keep: int = 7, tag: str | None = None) -> "Path":
    """Copy the database to data/backups/. Daily backups are rotated; tagged ones are kept."""
    folder = settings.DATA_DIR / "backups"
    folder.mkdir(exist_ok=True)
    dest = folder / (f"jobs-{tag}.db" if tag else f"jobs-{datetime.now(timezone.utc):%Y%m%d}.db")
    if not tag and dest.exists():
        return dest
    src, dst = sqlite3.connect(DB_PATH), sqlite3.connect(dest)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    dest.chmod(0o600)
    if not tag:
        for old in sorted(folder.glob("jobs-2*.db"))[:-keep]:
            old.unlink()
    return dest
