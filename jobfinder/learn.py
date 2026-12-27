"""Learn what you like from your own swipes: a small logistic regression, retrained as you swipe.

Every job you saved, researched or applied to is a "yes"; every job you passed is a "no". The model learns which
skills, title words, companies, boards, cities, experience asks and pay make you say yes, and scores new jobs 0-100
on that. It needs a few of each before it speaks (MIN_EACH); until then ranking works as before. Plain numpy,
trained in milliseconds, nothing leaves the machine.
"""
import logging
import re
import threading

import numpy as np
import pandas as pd

from . import store

log = logging.getLogger("jobfinder.learn")
YES = ("saved", "research", "applied", "interviewing", "offer", "closed")
NO = ("rejected",)
MIN_EACH = 10     # yes and no answers needed before the model is used
MIN_COUNT = 2     # a feature must appear in this many answered jobs to be learned
L2 = 1.0          # regularisation: keeps rare features from swinging the score
STEPS, RATE = 300, 0.5
_WORD = re.compile(r"[a-z][a-z0-9+#.]*")
_cache: dict = {}
_lock = threading.Lock()


def _company(name) -> str:
    return store._company(name)


def features(job) -> list[str]:
    """The facts about a job the model may weigh. `job` is a row (dict or Series) as store.load gives it."""
    get = job.get
    out = [f"s:{s}" for s in (get("skills") or [])]
    out += [f"t:{w}" for w in set(_WORD.findall(str(get("title") or "").lower())) if len(w) > 1]
    if get("company"):
        out.append(f"c:{_company(get('company'))}")
    for key in ("site", "search_city", "apply_mode"):
        v = get(key)
        if isinstance(v, str) and v:
            out.append(f"{key}:{v}")
    exp = get("exp_min")
    out.append("exp:none" if exp is None or pd.isna(exp) else f"exp:{min(int(exp), 6)}")
    pay = any(get(k) is not None and not pd.isna(get(k)) for k in ("min_amount", "max_amount", "est_min", "est_max"))
    out.append("pay:shown" if pay else "pay:none")
    return out


class Model:
    def __init__(self, vocab: dict[str, int], w: np.ndarray, b: float, n_yes: int, n_no: int):
        self.vocab, self.w, self.b, self.n_yes, self.n_no = vocab, w, b, n_yes, n_no

    def _rows(self, feats: list[list[str]]):
        rows, cols = [], []
        for i, fs in enumerate(feats):
            for f in fs:
                j = self.vocab.get(f)
                if j is not None:
                    rows.append(i)
                    cols.append(j)
        return np.asarray(rows, dtype=np.int64), np.asarray(cols, dtype=np.int64)

    def predict(self, df: pd.DataFrame) -> pd.Series:
        """Chance (0-100) that you'd say yes to each job."""
        if not len(df):
            return pd.Series(dtype=float, index=df.index)
        feats = [features(r) for r in df.to_dict("records")]
        rows, cols = self._rows(feats)
        z = np.bincount(rows, weights=self.w[cols], minlength=len(feats)) + self.b
        return pd.Series(100 / (1 + np.exp(-z)), index=df.index).round(1)


def train(feats: list[list[str]], labels: list[int]) -> Model | None:
    y = np.asarray(labels, dtype=float)
    n_yes, n_no = int(y.sum()), int(len(y) - y.sum())
    if n_yes < MIN_EACH or n_no < MIN_EACH:
        return None
    counts: dict[str, int] = {}
    for fs in feats:
        for f in set(fs):
            counts[f] = counts.get(f, 0) + 1
    vocab = {f: i for i, f in enumerate(sorted(f for f, n in counts.items() if n >= MIN_COUNT))}
    m = Model(vocab, np.zeros(len(vocab)), 0.0, n_yes, n_no)
    rows, cols = m._rows(feats)
    n = len(y)
    sample_w = np.where(y == 1, n / (2 * n_yes), n / (2 * n_no))  # balance yes and no, however lopsided
    b = float(np.log(n_yes / n_no))
    w = np.zeros(len(vocab))
    for _ in range(STEPS):
        z = np.bincount(rows, weights=w[cols], minlength=n) + b
        err = (1 / (1 + np.exp(-z)) - y) * sample_w
        grad = np.bincount(cols, weights=err[rows], minlength=len(vocab)) / n + L2 * w / n
        w -= RATE * grad
        b -= RATE * float(err.mean())
    m.w, m.b = w, b
    return m


def model(con) -> Model | None:
    """The model for your answers so far, retrained only when they changed."""
    key = con.execute("SELECT COUNT(*), MAX(COALESCE(stage_at, swiped_at, '')) FROM jobs WHERE status IN "
                      f"({','.join('?' * len(YES + NO))})", YES + NO).fetchone()
    with _lock:
        if _cache.get("key") == key:
            return _cache["model"]
        df = store.load(con, YES + NO, description=False)
        m = train([features(r) for r in df.to_dict("records")], [int(s in YES) for s in df["status"]]) if len(df) else None
        if m:
            log.info("learned from %d yes / %d no", m.n_yes, m.n_no)
        _cache.update(key=key, model=m)
        return m
