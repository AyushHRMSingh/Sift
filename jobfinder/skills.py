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


def term_pattern(terms) -> re.Pattern | None:
    """One regex for a list of words you never want in a job title. A word that names a skill ("Java", ".NET")
    uses that skill's own pattern, so "Java" doesn't catch "JavaScript"; any other word must stand alone
    ("SAP" doesn't catch "Sapient"), case ignored."""
    by_name = {k.lower(): v for k, v in packs.active().field.skills.items()}
    parts = []
    for term in terms or ():
        t = str(term or "").strip()
        if not t:
            continue
        if t.lower() in by_name:
            parts.append(f"(?:{by_name[t.lower()]})")
            continue
        left = r"(?<![a-z0-9])" if t[0].isalnum() else ""
        right = r"(?![a-z0-9])" if t[-1].isalnum() else ""
        parts.append(left + re.escape(t.lower()) + right)
    return re.compile("|".join(parts), re.I) if parts else None


def title_blocked(titles: pd.Series, terms) -> pd.Series:
    """True for titles that name any of `terms` (see term_pattern)."""
    rx = term_pattern(terms)
    if rx is None or not len(titles):
        return pd.Series(False, index=titles.index)
    return titles.fillna("").map(lambda t: bool(rx.search(t))).astype(bool)


# How much a skill counts towards the match, by where the posting names it.
IN_TITLE, REQUIRED, OPTIONAL = 2.0, 1.0, 0.5
# A heading that starts a nice-to-have section; any other heading ends one.
_OPTIONAL_HEAD = re.compile(r"\b(nice[\s-]to[\s-]have|good[\s-]to[\s-]have|preferred|bonus|desirable|plus points?|"
                            r"added advantage|optional)\b", re.I)
# A sentence or bullet that marks what it names as optional, wherever it is.
_OPTIONAL_LINE = re.compile(r"\b(a plus|plus point|nice[\s-]to[\s-]have|good[\s-]to[\s-]have|preferred|bonus|"
                            r"added advantage|an advantage|desirable|optional|familiarity with|exposure to)\b", re.I)
_SEGMENT = re.compile(r"[^\n]+?(?:[.;!?](?=\s)|\n|$)|\n")  # sentences and lines


def _is_heading(seg: str) -> bool:
    if re.match(r"\s*(?:[-*+•·▪◦]|\d{1,2}[.)])\s", seg):  # a bullet is never a heading
        return False
    t = seg.strip().strip("*#_ ").strip()
    return bool(t) and len(t) <= 60 and (t.endswith(":") or seg.lstrip().startswith(("#", "**")) or
                                         not re.search(r"[.!?,;]", t))


def _optional_spans(text: str) -> list[tuple[int, int]]:
    """(start, end) of the parts of a posting that are nice-to-have: sections under a "Nice to have" style heading,
    and single sentences or bullets that say "is a plus", "preferred" and the like."""
    spans, in_optional = [], False
    for m in _SEGMENT.finditer(text):
        seg = m.group(0)
        if not seg.strip():
            continue
        if _is_heading(seg):
            in_optional = bool(_OPTIONAL_HEAD.search(seg))
            continue
        if in_optional or _OPTIONAL_LINE.search(seg):
            spans.append((m.start(), m.end()))
    return spans


def weigh(title: str, description: str) -> dict[str, float]:
    """Each skill a posting names, weighted by how much it matters to the job: IN_TITLE when the title names it
    (it is what the job is about), REQUIRED when the description asks for it anywhere outside a nice-to-have part,
    OPTIONAL when it only comes up as nice to have."""
    title, desc = title or "", description or ""
    spans = _optional_spans(desc)
    out: dict[str, float] = {}
    for name, rx in _compiled().items():
        if rx.search(title):
            out[name] = IN_TITLE
            continue
        best = 0.0
        for m in rx.finditer(desc):
            pos = m.start()
            best = OPTIONAL if any(a <= pos < b for a, b in spans) else REQUIRED
            if best == REQUIRED:
                break
        if best:
            out[name] = best
    return out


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


def _weights(row_skills, row_weights) -> dict[str, float]:
    w = row_weights if isinstance(row_weights, dict) and row_weights else {}
    return {s: float(w.get(s, REQUIRED)) for s in row_skills}


def add_match(df: pd.DataFrame, mine: list[str], years: float | None = None) -> pd.DataFrame:
    """match_% = weighted share of a job's skills you have: a skill in the title counts double, a nice-to-have one
    half (see `weigh`; rows without weights count every skill once). The total has a floor of 5, so a posting naming
    one skill can't hit 100%. missing = skills you lack, the ones that matter most first; exp_ok = the posting's
    minimum experience is within reach."""
    df = df.copy()
    have = set(mine)
    ws = [_weights(s, w) for s, w in zip(df["skills"], df["skill_weights"] if "skill_weights" in df else [None] * len(df))]
    df["missing"] = [sorted((x for x in w if x not in have), key=lambda x: -w[x]) for w in ws]
    df["match_%"] = [round(100 * sum(v for k, v in w.items() if k in have) / max(sum(w.values()), 5)) if w else None
                     for w in ws]
    if years is not None:
        df["exp_ok"] = df["exp_min"].map(lambda m: m is None or pd.isna(m) or m <= reach(years)).astype(bool)  # empty map gives float64, which df[...] reads as column labels
    return df


def gaps(df: pd.DataFrame, mine: list[str]) -> pd.DataFrame:
    """Skills in demand that you lack, ranked by share of jobs."""
    d = demand(df)
    return d[~d["skill"].isin(mine)].reset_index(drop=True)
