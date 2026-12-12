import re
from collections import Counter

import pandas as pd

from . import packs

_cache: tuple[str, dict[str, re.Pattern]] | None = None


def __getattr__(name):
    if name == "SKILLS":  # skill name -> regex, from the active field packs
        return packs.active().field.skills
    raise AttributeError(name)


def _compiled() -> dict[str, re.Pattern]:
    global _cache
    ctx = packs.active()
    if _cache is None or _cache[0] != ctx.version:
        _cache = (ctx.version, {k: re.compile(v, re.I) for k, v in ctx.field.skills.items()})
    return _cache[1]


def extract(text: str) -> set[str]:
    text = text or ""
    return {k for k, rx in _compiled().items() if rx.search(text)}


def add_skills(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    blob = df["title"].fillna("") + " \n " + df["description"].fillna("")
    df["skills"] = blob.map(lambda t: sorted(extract(t)))
    return df


def demand(df: pd.DataFrame) -> pd.DataFrame:
    """Skill -> job count and share of jobs. Only jobs that have a description are counted."""
    if "has_desc" in df:
        d = df[df["has_desc"].astype(bool)]
    else:
        d = df[df["description"].fillna("").str.len() > 50] if "description" in df else df
    if "skills" not in d:
        d = add_skills(d)
    counts = Counter(s for row in d["skills"] for s in row)
    out = pd.DataFrame(counts.most_common(), columns=["skill", "jobs"])
    out["share_%"] = (out["jobs"] / max(len(d), 1) * 100).round(1)
    return out


def pdf_text(file) -> str:
    from pypdf import PdfReader
    from .experience import normalize
    return normalize("\n".join((p.extract_text() or "") for p in PdfReader(file).pages[:25]))


STRETCH_FROM = 3  # years of experience from which a posting asking one year more still counts as within reach


def reach(years: float) -> float:
    """The highest minimum experience a posting may ask for and still be shown. Early-career people (under 3 years)
    are held to the posting's stated minimum: that rung is the hardest to get past, and an application a screen
    rejects on years alone is wasted. From 3 years a posting asking one year more is kept as a stretch."""
    return years + 1 if years >= STRETCH_FROM else years


def add_match(df: pd.DataFrame, mine: list[str], years: float | None = None) -> pd.DataFrame:
    """match_% = share of a job's detected skills you have (floor of 5 so 1-skill postings can't hit 100%);
    missing = skills you lack; exp_ok = the posting's minimum experience is within reach."""
    df = df.copy()
    have = set(mine)
    df["missing"] = df["skills"].map(lambda s: [x for x in s if x not in have])
    df["match_%"] = df["skills"].map(lambda s: round(100 * len(have & set(s)) / max(len(s), 5)) if s else None)
    if years is not None:
        df["exp_ok"] = df["exp_min"].map(lambda m: m is None or pd.isna(m) or m <= reach(years)).astype(bool)  # empty map gives float64, which df[...] reads as column labels
    return df


def gaps(df: pd.DataFrame, mine: list[str]) -> pd.DataFrame:
    """Skills in demand that you lack, ranked by share of jobs."""
    d = demand(df)
    return d[~d["skill"].isin(mine)].reset_index(drop=True)
