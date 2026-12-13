"""Profile-aware views over the job store."""
import pandas as pd

from . import settings, skills, store
from .experience import parse_experience


class Profile:
    def __init__(self, con):
        self.resume_text, self.skills = store.load_profile(con)
        self.experience = parse_experience(self.resume_text) if self.resume_text else None
        override = store.get_kv(con, "years")
        parsed = self.experience["years"] if self.experience else None
        self.years = override if override is not None else parsed
        # with full descriptions on, LinkedIn jobs whose description is still being refetched wait off the queue
        self.await_desc = (store.get_kv(con, "scan_config", {}) or {}).get("full_descriptions", True)
        self.blocked = store.blocked_companies(con)


def posted_day(df: pd.DataFrame) -> pd.Series:
    """Day a job went up: the board's posted date, else the day we first saw it."""
    seen = pd.to_datetime(df["first_seen"], format="ISO8601", utc=True).dt.tz_localize(None)
    return df["date_posted"].astype("datetime64[ns]").fillna(seen.astype("datetime64[ns]")).dt.normalize()


CROWD = ((200, 25), (50, 10))  # applicants >= n: points off the match; few or unknown applicants cost nothing
REPOSTED = 15                  # reposted listings are often stale or perpetually open


def worth(df: pd.DataFrame) -> pd.Series:
    """How worth applying a job is: its match %, less points for a crowded or reposted listing. Applying early,
    while few have, gets noticeably more replies. Without a profile every match counts as 50."""
    score = pd.to_numeric(df.get("match_%"), errors="coerce").fillna(50) if "match_%" in df else pd.Series(50.0, df.index)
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


def ranked(df: pd.DataFrame, profile: Profile, hide_senior_exp: bool = True) -> pd.DataFrame:
    """The swipe queue: fresh, not at a blocked company, not waiting on a description, not far too senior, in `order`."""
    if len(df) and getattr(profile, "blocked", None):
        df = df.loc[~store.blocked_mask(df, profile.blocked)]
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
    return order(df.drop(columns="_day"))
