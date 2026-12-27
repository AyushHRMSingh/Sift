"""Profile-aware views over the job store: what to hide, and in what order to show the rest."""
import re
import sqlite3

import pandas as pd

from . import learn, salary, settings, skills, store
from .experience import parse_experience


class Profile:
    def __init__(self, con):
        self.resume_text, self.skills = store.load_profile(con)
        self.experience = parse_experience(self.resume_text) if self.resume_text else None
        override = store.get_kv(con, "years")
        parsed = self.experience["years"] if self.experience else None
        self.years = override if override is not None else parsed
        cfg = store.get_kv(con, "scan_config", {}) or {}
        # with full descriptions on, LinkedIn jobs whose description is still being refetched wait off the queue
        self.await_desc = cfg.get("full_descriptions", True)
        self.blocked = store.blocked_companies(con)
        self.blocked_terms = store.blocked_terms(con)
        # what you are looking for, for title fit: your search terms and the job titles on your resume
        self.targets = list(cfg.get("queries") or []) + [r["title"] for r in (self.experience or {}).get("roles", [])]
        ans = store.get_kv(con, "answers") or {}
        self.pay_floor = salary.parse_amount(ans.get("current_ctc")) or None   # "0" (fresher) means no floor
        self.pay_target = salary.parse_amount(ans.get("expected_ctc")) or None
        self._con = con

    @property
    def model(self):
        """What your swipes taught (learn.py), or None until there are enough of them."""
        if not hasattr(self, "_model"):
            try:
                self._model = learn.model(self._con)
            except sqlite3.ProgrammingError:  # the connection the profile was read with is closed by now
                con = store.connect()
                try:
                    self._model = learn.model(con)
                finally:
                    con.close()
        return self._model


def posted_day(df: pd.DataFrame) -> pd.Series:
    """Day a job went up: the board's posted date, else the day we first saw it."""
    seen = pd.to_datetime(df["first_seen"], format="ISO8601", utc=True).dt.tz_localize(None)
    return df["date_posted"].astype("datetime64[ns]").fillna(seen.astype("datetime64[ns]")).dt.normalize()


CROWD = ((200, 25), (50, 10))  # applicants >= n: points off the match; few or unknown applicants cost nothing
REPOSTED = 15                  # reposted listings are often stale or perpetually open


# How the fit scores (each 0-100) are blended into one; a score a job lacks is left out and the rest reweighed.
BLEND = (("match_%", 0.45), ("liked", 0.25), ("resume_pct", 0.20), ("title_fit", 0.10))
PAY_BELOW, PAY_MEETS = 15, 5  # points off when a job pays less than you earn now; on when it pays what you ask


def worth(df: pd.DataFrame) -> pd.Series:
    """How worth applying a job is: its fit (skill match, what your swipes taught, resume similarity, title fit;
    see `enrich`), less points for a crowded or reposted listing, plus or minus for pay. Applying early, while few
    have, gets noticeably more replies. Without a profile every match counts as 50."""
    num, den = pd.Series(0.0, df.index), pd.Series(0.0, df.index)
    for col, w in BLEND:
        if col not in df:
            continue
        v = pd.to_numeric(df[col], errors="coerce")
        if col == "match_%":
            v = v.fillna(50)
        num += v.fillna(0) * w
        den += v.notna() * w
    score = (num / den.where(den > 0)).fillna(50)
    if "pay_adj" in df:
        score += pd.to_numeric(df["pay_adj"], errors="coerce").fillna(0)
    n = pd.to_numeric(df["applicants"], errors="coerce") if "applicants" in df else pd.Series(float("nan"), df.index)
    for at_least, off in CROWD:
        score = score.where(~(n >= at_least), score - off)
        n = n.where(~(n >= at_least))  # each job pays one band only
    reposted = pd.to_numeric(df["reposted"], errors="coerce").fillna(0) if "reposted" in df else 0
    return score - REPOSTED * (reposted > 0)


def order(df: pd.DataFrame) -> pd.DataFrame:
    """Freshest day first; within a day, most worth applying first. Time matters more than fit."""
    if not len(df):
        return df
    return df.assign(_day=posted_day(df), worth=worth(df)).sort_values(
        ["_day", "worth"], ascending=False, na_position="last").drop(columns="_day")


# ------------------------------------------------------------------ title fit
_SYN = {"dev": "developer", "devs": "developer", "engg": "engineer", "eng": "engineer", "engr": "engineer",
        "sde": "software development engineer", "swe": "software engineer", "fullstack": "full stack",
        "frontend": "front end", "backend": "back end", "js": "javascript", "nodejs": "node", "node.js": "node",
        "reactjs": "react", "react.js": "react", "programmer": "developer", "development": "developer",
        "engineering": "engineer", "engineers": "engineer", "developers": "developer"}
_NOISE = {"fresher", "freshers", "junior", "jr", "entry", "level", "graduate", "grad", "i", "1", "the", "and", "of",
          "for", "with", "in", "at", "a", "an", "to", "new", "remote", "hybrid", "onsite", "immediate", "joiner",
          "joiners", "hiring", "urgent", "trainee", "associate", "intern", "internship"}


def _words(title) -> set[str]:
    t = str(title or "").lower().replace("full-stack", "full stack").replace("front-end", "front end") \
        .replace("back-end", "back end")
    out = set()
    for w in re.findall(r"[a-z0-9+#.]+", t):
        w = w.strip(".")
        out.update(_SYN.get(w, w).split())
    return out - _NOISE


def title_fit(df: pd.DataFrame, profile) -> pd.Series | None:
    """0-100: how well each job's title fits what you look for. Half is how much of your best-matching search term
    or past job title it covers ("Python Developer" covers all of "python developer", "Java Developer" half), half
    is how many of the skills the title names you have (a ".NET Developer" title for a Python resume scores low).
    None when there is nothing to compare with."""
    targets = [w for w in (_words(t) for t in getattr(profile, "targets", []) or []) if w]
    mine = set(getattr(profile, "skills", []) or [])
    if not targets and not mine or not len(df):
        return None
    weights = df["skill_weights"] if "skill_weights" in df else pd.Series([{}] * len(df), df.index)
    out = []
    for title, w in zip(df["title"], weights):
        words = _words(title)
        cover = max((len(words & t) / len(t) for t in targets), default=None)
        named = [s for s, v in (w or {}).items() if v >= skills.IN_TITLE]
        have = sum(s in mine for s in named) / len(named) if named and mine else None
        parts = [x for x in (cover, have) if x is not None]
        out.append(round(100 * sum(parts) / len(parts)) if parts else None)
    return pd.Series(out, index=df.index, dtype="float")


def _pay_adj(df: pd.DataFrame, profile) -> pd.Series | None:
    floor, target = getattr(profile, "pay_floor", None), getattr(profile, "pay_target", None)
    if not (floor or target) or not len(df):
        return None
    adj = []
    for job in df.to_dict("records"):
        lo, hi = salary.annual(job)
        top, bottom = hi or lo, lo or hi
        adj.append(-PAY_BELOW if floor and top and top < floor else PAY_MEETS if target and bottom and bottom >= target else 0)
    return pd.Series(adj, index=df.index)


def enrich(df: pd.DataFrame, profile) -> pd.DataFrame:
    """Add the fit scores `worth` blends: title_fit, resume_pct (resume similarity as a percentile among these
    jobs), liked (what your swipes taught; once there are enough) and pay_adj."""
    if not len(df):
        return df
    df = df.copy()
    fit = title_fit(df, profile)
    if fit is not None:
        df["title_fit"] = fit
    if "resume_sim" in df and getattr(profile, "resume_text", "") and df["resume_sim"].notna().any():
        df["resume_pct"] = (pd.to_numeric(df["resume_sim"], errors="coerce").rank(pct=True) * 100).round()
    m = profile.model if hasattr(profile, "model") else None
    if m is not None:
        df["liked"] = m.predict(df)
    pay = _pay_adj(df, profile)
    if pay is not None:
        df["pay_adj"] = pay
    return df


def reasons(row) -> list[str]:
    """A few words on why a job ranks where it does, for the card."""
    get = row.get
    out = []
    liked, sim, fit, pay = (get(k) for k in ("liked", "resume_pct", "title_fit", "pay_adj"))
    if liked is not None and pd.notna(liked):
        if liked >= 70:
            out.append("like jobs you saved")
        elif liked <= 30:
            out.append("like jobs you passed")
    if sim is not None and pd.notna(sim) and sim >= 80:
        out.append("close to your resume")
    if fit is not None and pd.notna(fit) and fit <= 35:
        out.append("title is off your searches")
    if pay is not None and pd.notna(pay) and pay < 0:
        out.append("pays less than you earn now")
    elif pay is not None and pd.notna(pay) and pay > 0:
        out.append("pays what you ask")
    return out


def hide(df: pd.DataFrame, profile) -> pd.DataFrame:
    """Drop jobs at blocked companies and jobs whose title names a blocked term."""
    if len(df) and getattr(profile, "blocked", None):
        df = df.loc[~store.blocked_mask(df, profile.blocked)]
    if len(df) and getattr(profile, "blocked_terms", None):
        df = df.loc[~skills.title_blocked(df["title"], profile.blocked_terms)]
    return df


def ranked(df: pd.DataFrame, profile: Profile, hide_senior_exp: bool = True) -> pd.DataFrame:
    """The swipe queue: fresh, not hidden (company or title blocked), not waiting on a description, not far too
    senior, in `order`."""
    df = hide(df, profile)
    if len(df):
        df = df.assign(_day=posted_day(df))
        if settings.STALE_DAYS:
            df = df[df["_day"] >= pd.Timestamp.now("UTC").tz_localize(None).normalize() - pd.Timedelta(days=settings.STALE_DAYS)]
    else:
        df = df.assign(_day=pd.Series(dtype="datetime64[ns]"))
    if getattr(profile, "await_desc", False) and len(df) and "desc_tries" in df:
        from .descriptions import MAX_TRIES, WAIT_HOURS
        seen = pd.to_datetime(df["first_seen"], format="ISO8601", utc=True)
        fresh = seen > pd.Timestamp.now("UTC") - pd.Timedelta(hours=WAIT_HOURS)
        waiting = (df["site"] == "linkedin") & ~df["has_desc"].astype(bool) & (df["desc_tries"].fillna(0) < MAX_TRIES) & fresh
        df = df.loc[~waiting]
    df = skills.add_match(df, profile.skills, profile.years)
    if hide_senior_exp and profile.years is not None:
        df = df.loc[df["exp_ok"]]
    return order(enrich(df.drop(columns="_day"), profile))
