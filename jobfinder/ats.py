"""How hiring software would see a resume, simulated without an LLM.

Two parts:

1. Readers. Applicant tracking systems don't share one PDF parser. The common ways they go wrong are known: reading in
   content-stream order instead of visual order, dropping the page header/footer band (where many templates put
   contact details), and old parsers dropping every non-ASCII glyph (ligatures like "fi" in "certified", icon fonts,
   fancy bullets). We read the PDF four ways and show, field by field, which readers still find it.

2. Keyword screens. Recruiters filter and rank applicants by the posting's own keywords, and many systems match the
   literal spelling: "Node.js" in the posting does not find "NodeJS" in the resume. For every scanned posting with a
   description we check its skills as the posting spells them, plus its experience floor, and add it up: how many
   screens you'd pass, which spellings to align, which missing skills would pass the most extra screens.

All of it is a rule-of-thumb simulation, not any vendor's real scoring.
"""
import io
import re
import unicodedata
from collections import Counter, defaultdict

import pandas as pd

from . import skills as skillmod

PASS_SHARE = 0.6  # a posting's keywords you must show (literally) to count as passing its screen; a common rule of thumb
EDGE = 0.07       # header/footer band some parsers drop: top and bottom 7% of the page
MAX_JOBS = 1500   # newest postings screened


# ------------------------------------------------------------------ readers
def _strict(text: str) -> str:
    """An old parser: anything outside plain ASCII is dropped, ligatures included ("certiﬁed" -> "certied")."""
    return "".join(c if ord(c) < 128 else (" " if unicodedata.category(c).startswith("Z") else "") for c in text)


def _no_edges(page) -> str:
    """Page text without the header and footer bands."""
    box = page.mediabox
    lo, hi = float(box.bottom) + EDGE * float(box.height), float(box.top) - EDGE * float(box.height)
    parts: list[str] = []

    def visit(text, cm, tm, font, size):
        y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
        if lo <= y <= hi or not text.strip():
            parts.append(text)
    page.extract_text(visitor_text=visit)
    return "".join(parts)


READERS = {
    "layout": "Layout-aware (modern parsers)",
    "content": "Content order (many ATS)",
    "no_edges": "Header & footer stripped",
    "strict": "Old parser, ASCII only",
}


def _modern(text: str) -> str:
    """Modern parsers fold compatibility characters: the ligature "ﬁ" becomes "fi", full-width letters plain."""
    return unicodedata.normalize("NFKC", text)


def read(data: bytes, max_pages: int = 5) -> dict[str, str]:
    """The resume's text as each kind of reader gets it."""
    from pypdf import PdfReader
    pages = list(PdfReader(io.BytesIO(data)).pages)[:max_pages]
    content = "\n".join(p.extract_text() or "" for p in pages)
    out = {"layout": _modern("\n".join(p.extract_text(extraction_mode="layout") or "" for p in pages)),
           "content": _modern(content)}
    try:
        out["no_edges"] = _modern("\n".join(_no_edges(p) for p in pages))
    except Exception:  # odd PDFs: treat as unreadable this way rather than fail the whole check
        out["no_edges"] = ""
    out["strict"] = _strict(content)
    return out


EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PHONE = re.compile(r"(?<!\d)(?:\+?\d[\d\s().-]{8,16}\d)(?!\d)")
DATE = re.compile(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?:19|20)\d\d", re.I)
SECTIONS = {"Experience": r"experience|employment|internships?", "Education": r"education|academics?",
            "Skills": r"skills|technologies|tech stack", "Projects": r"projects"}


def fields(text: str, name: str | None = None) -> dict:
    """What a parser pulls out of this text."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    heads = {k for k, rx in SECTIONS.items()
             if any(re.fullmatch(rf"(?:[a-z]+ )?(?:{rx})(?: [a-z]+)?", ln.strip(" :•|-–").lower()) for ln in lines)}
    phone = next((m.group(0) for m in PHONE.finditer(text) if 10 <= len(re.sub(r"\D", "", m.group(0))) <= 13), None)
    email = EMAIL.search(text)
    flat = re.sub(r"\s+", " ", text).lower()
    return {"name": bool(name) and name.lower() in flat, "email": email.group(0) if email else None, "phone": phone,
            "sections": heads, "dates": len(DATE.findall(text)), "skills": skillmod.extract(text)}


def compare(texts: dict[str, str], name: str | None = None) -> dict:
    """Field by field, which readers find it. `lost` lists the problems worth telling: something the best reader
    finds that another reader loses."""
    got = {k: fields(v, name) for k, v in texts.items()}
    rows, lost = [], []
    best = got.get("layout") or next(iter(got.values()))

    def row(label, per):
        rows.append({"field": label, **per})
        missing = [READERS[k] for k, ok in per.items() if not ok]
        if missing and any(per.values()):
            lost.append({"field": label, "readers": missing})

    if name:
        row("Name", {k: g["name"] for k, g in got.items()})
    row("Email", {k: bool(g["email"]) for k, g in got.items()})
    row("Phone", {k: bool(g["phone"]) for k, g in got.items()})
    for sec in sorted(best["sections"]):
        row(f"'{sec}' heading", {k: sec in g["sections"] for k, g in got.items()})
    row("Job dates", {k: g["dates"] >= max(1, best["dates"] // 2) for k, g in got.items()})
    all_skills = set().union(*(g["skills"] for g in got.values()))
    dropped = {k: sorted(all_skills - g["skills"]) for k, g in got.items()}
    for k, d in dropped.items():
        if d:
            lost.append({"field": "Skills: " + ", ".join(d[:8]) + ("…" if len(d) > 8 else ""), "readers": [READERS[k]]})
    return {"readers": READERS, "rows": rows, "lost": lost,
            "skills": {k: len(g["skills"]) for k, g in got.items()}}


def advice(lost: list[dict]) -> list[str]:
    """Plain fixes for what got lost."""
    out = []
    fields_lost = {x["field"]: x["readers"] for x in lost}
    edge = READERS["no_edges"]
    if any(edge in r for f, r in fields_lost.items() if f in ("Email", "Phone", "Name")):
        out.append("Contact details sit in the page header or footer band. Move them into the body, just under your name.")
    if any(READERS["strict"] in r for r in fields_lost.values()):
        out.append("Some text only survives with Unicode: fancy bullets, icon fonts or ligatures (the 'fi' in 'certified'). "
                   "Use plain hyphens or round bullets, plain words instead of icons, and a common font.")
    if any(READERS["content"] in r for r in fields_lost.values()):
        out.append("Reading order breaks when the page isn't read visually: usually columns, tables or text boxes. "
                   "A single-column layout fixes it.")
    return out


# ------------------------------------------------------------------ keyword screens
def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip().lower())


def _has(flat: str, form: str) -> bool:
    """`form` as a whole word or phrase in the (normalised) text, the way a keyword search matches."""
    return re.search(rf"(?<![\w.+#]){re.escape(form)}(?![\w+#])", flat) is not None


def spellings(text: str, skill_names) -> dict[str, str]:
    """skill -> how this text spells it (its most frequent match)."""
    rx = skillmod._compiled()
    out = {}
    for s in skill_names:
        if s in rx:
            found = Counter(_norm(m.group(0)) for m in rx[s].finditer(text or ""))
            if found:
                out[s] = found.most_common(1)[0][0]
    return out


def screen(resume: str, jobs: pd.DataFrame, years: float | None = None) -> dict | None:
    """Run the resume through every posting's keyword screen. `jobs` needs description, skills, exp_min.
    None when there are too few postings with descriptions to say anything."""
    if jobs is None or not len(jobs):
        return None
    jobs = jobs[jobs["description"].fillna("").str.len() > 200].head(MAX_JOBS)
    if len(jobs) < 10:
        return None
    flat = _norm(resume)
    mine = skillmod.extract(resume)
    mine_spelled = spellings(resume, mine)
    passed = literal_pass = knocked = 0
    near: Counter = Counter()        # missing skill -> screens it alone would flip to pass
    respell: dict = defaultdict(Counter)  # skill -> {posting spelling: postings} where you spell it differently
    per_job = []
    for j in jobs.to_dict("records"):
        want = [s for s in (j.get("skills") or []) if s in skillmod._compiled()]
        if not want:
            continue
        spelled = spellings(j["description"] + " " + (j.get("title") or ""), want)
        literal = {s for s, form in spelled.items() if _has(flat, form)}
        have = {s for s in want if s in mine}
        need = max(1, round(PASS_SHARE * len(want)))
        too_senior = years is not None and pd.notna(j.get("exp_min")) and j["exp_min"] > skillmod.reach(years)
        ok_literal, ok_skill = len(literal) >= need, len(have) >= need
        knocked += too_senior
        literal_pass += ok_literal and not too_senior
        passed += ok_skill and not too_senior
        for s in have - literal:
            if s in spelled and mine_spelled.get(s) and mine_spelled[s] != spelled[s]:
                respell[s][spelled[s]] += 1
        if not too_senior and len(have) == need - 1:
            for s in set(want) - have:
                near[s] += 1
        per_job.append({"job_url": j["job_url"], "literal": len(literal), "skill": len(have), "need": need,
                        "of": len(want), "pass": ok_literal and not too_senior, "too_senior": too_senior})
    n = len(per_job)
    if not n:
        return None
    fixes = sorted(({"skill": s, "yours": mine_spelled.get(s), "theirs": c.most_common(1)[0][0], "jobs": sum(c.values())}
                    for s, c in respell.items()), key=lambda x: -x["jobs"])
    eligible = n - knocked
    return {
        "jobs": n, "knocked": knocked, "eligible": eligible, "pass": literal_pass, "pass_if_synonyms": passed,
        "pass_pct": round(100 * literal_pass / eligible) if eligible else 0,
        "synonym_pct": round(100 * passed / eligible) if eligible else 0,
        "respell": fixes[:8],
        "lifts": [{"skill": s, "jobs": c} for s, c in near.most_common(8)],
        "per_job": {p["job_url"]: p for p in per_job},
    }
