"""How close each posting's text is to your resume, beyond the skill list: TF-IDF cosine similarity.

The skill dictionary only knows the skills it lists; this catches the rest (domains, tools, the kind of work) by
comparing words. Your resume is the query: each of its words is weighted by how rare it is among stored postings,
so "payments" or "kubernetes" count for far more than "team". Scores are stored per job (jobs.resume_sim) and
computed for new jobs as they come; a new resume recomputes them all. No model, no network: plain counting.
"""
import hashlib
import logging
import math
import re
from collections import Counter

from . import store

log = logging.getLogger("jobfinder.similarity")
TOKEN = re.compile(r"[a-z][a-z0-9+#]*(?:\.[a-z0-9]+)*")
STOP = set("""
a about above across after again against all also am an and any are as at be because been before being below
between both but by can could did do does doing down during each etc few for from further had has have having
he her here hers him his how i if in into is it its itself just me more most my no nor not now of off on once
only or other our ours out over own per same she should so some such than that the their them then there these
they this those through to too under until up us very via was we were what when where which while who whom why
will with within without would you your yours yourself
able ability across experience experienced years year work working team teams strong good great excellent
knowledge understanding skills skill including include well using use used new role job candidate candidates
company opportunity responsibilities requirements required preferred plus must etc looking join help make
ensure provide based related equivalent degree bachelor bachelors master masters field relevant various multiple
""".split())
MAX_CHARS = 20000


def tokens(text: str | None) -> list[str]:
    return [t for t in TOKEN.findall((text or "").lower()[:MAX_CHARS]) if len(t) > 1 and t not in STOP]


def _vec(counts: Counter, idf: dict[str, float], default_idf: float) -> dict[str, float]:
    return {t: (1 + math.log(n)) * idf.get(t, default_idf) for t, n in counts.items()}


def score(resume_vec: dict[str, float], resume_norm: float, idf: dict[str, float], default_idf: float,
          title: str | None, description: str | None) -> float:
    """Cosine similarity (0..1) of a posting with the resume. The posting's own norm counts all its words, so a
    posting that is mostly about other things scores lower than one that is mostly about you."""
    counts = Counter(tokens(f"{title or ''} {title or ''} {description or ''}"))  # the title counts twice
    if not counts or not resume_norm:
        return 0.0
    vec = _vec(counts, idf, default_idf)
    norm = math.sqrt(sum(v * v for v in vec.values()))
    dot = sum(v * resume_vec[t] for t, v in vec.items() if t in resume_vec)
    return round(dot / (norm * resume_norm), 4) if norm else 0.0


def _model(con, resume: str) -> dict:
    """Document frequencies of the resume's words over every stored posting. Rebuilt per resume."""
    words = set(tokens(resume))
    df: Counter = Counter()
    n = 0
    for title, desc in con.execute("SELECT title, description FROM jobs"):
        n += 1
        df.update(words & set(tokens(f"{title or ''} {desc or ''}")))
    idf = {t: math.log((n + 1) / (df[t] + 1)) + 1 for t in words}
    return {"idf": idf, "default_idf": math.log(n + 1) + 1, "n": n}  # unseen words: as rare as can be


def refresh(con, limit: int | None = None) -> int:
    """Score the jobs that have no score yet, or every job when the resume changed. Returns how many were scored."""
    resume = store.load_profile(con)[0]
    if not resume:
        return 0
    key = hashlib.sha1(resume.encode()).hexdigest()
    model = store.get_kv(con, "similarity_model")
    if not model or model.get("key") != key:
        model = {**_model(con, resume), "key": key}
        store.set_kv(con, "similarity_model", model)
        con.execute("UPDATE jobs SET resume_sim=NULL")
    idf, default_idf = model["idf"], model["default_idf"]
    rvec = _vec(Counter(tokens(resume)), idf, default_idf)
    rnorm = math.sqrt(sum(v * v for v in rvec.values()))
    q = "SELECT job_url, title, description FROM jobs WHERE resume_sim IS NULL"
    rows = con.execute(q + (f" LIMIT {int(limit)}" if limit else "")).fetchall()
    con.executemany("UPDATE jobs SET resume_sim=? WHERE job_url=?",
                    [(score(rvec, rnorm, idf, default_idf, t, d), u) for u, t, d in rows])
    con.commit()
    if rows:
        log.info("resume similarity: scored %d jobs", len(rows))
    return len(rows)
