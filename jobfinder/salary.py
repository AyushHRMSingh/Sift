"""Pay written in a posting's description, for the many postings whose board shows none.

Only explicit figures count: a range or an "up to" with a pay unit ("8-12 LPA", "₹6,00,000 - ₹8,00,000 per annum",
"₹25,000 per month", "$90k-$120k"). Bare numbers are never taken as pay ("5-7 years" is not a salary). Results are
annual amounts in the region's currency, checked against the region's sane range.
"""
import re

from . import packs

_NUM = r"(\d+(?:,\d{2,3})*(?:\.\d+)?)"
_DASH = r"\s*(?:-|–|—|to)\s*"
_LAKH = r"(?:lpa|l\.p\.a\.?|lakhs?|lacs?|lakh)\b(?:\s*(?:per\s*annum|p\.?\s?a\.?))?"
_PERIOD = (r"(per\s*month|/\s*month|/\s*mo\b|p\.?\s?m\.?(?![a-z])|monthly|a\s*month|"
           r"per\s*annum|p\.?\s?a\.?(?![a-z])|per\s*year|/\s*year|/\s*yr\b|annually|a\s*year|yearly)?")
_UPTO = r"(?:up\s*to|upto|max(?:imum)?(?:\s*of)?)\s*:?\s*"
_STATED = r"(?:ctc|salary|package|stipend|compensation|pay)(?:\s*(?:of|is|:))?\s*:?\s*"


def _amount(s: str) -> float:
    return float(s.replace(",", ""))


def _period(word: str | None) -> str | None:
    w = re.sub(r"\s", "", (word or "").lower())
    if not w:
        return None
    return "monthly" if any(k in w for k in ("month", "mo", "pm")) else "yearly"


def _patterns(region) -> list[tuple[re.Pattern, str]]:
    """(pattern, kind) for the region: lakh forms only where pay is written in lakhs, currency-symbol forms for
    the region's own currency."""
    s = region.salary
    out = []
    if str(s.get("unit_label", "")).upper() == "LPA":
        out += [(re.compile(rf"{_NUM}{_DASH}{_NUM}\s*{_LAKH}", re.I), "lakh_range"),
                (re.compile(rf"{_UPTO}(?:₹|rs\.?|inr)?\s*{_NUM}\s*{_LAKH}", re.I), "lakh_upto"),
                (re.compile(rf"{_STATED}(?:₹|rs\.?|inr)?\s*{_NUM}\s*{_LAKH}", re.I), "lakh_stated")]
    sym = {"INR": r"(?:₹|rs\.?|inr)", "USD": r"(?:\$|usd)", "EUR": r"(?:€|eur)", "GBP": r"(?:£|gbp)"}.get(s["currency"])
    if sym:
        k = r"\s*(k)?" if s["currency"] != "INR" else r"()"
        out += [(re.compile(rf"{sym}\s*{_NUM}{k}{_DASH}(?:{sym})?\s*{_NUM}{k}\s*(?:/-)?\s*{_PERIOD}", re.I), "range"),
                (re.compile(rf"{_UPTO}{sym}\s*{_NUM}{k}\s*(?:/-)?\s*{_PERIOD}", re.I), "upto"),
                (re.compile(rf"{sym}\s*{_NUM}{k}\s*(?:/-)?\s*{_PERIOD}", re.I), "single")]
    return out


def from_text(text: str | None, region=None) -> tuple[float | None, float | None]:
    """(min, max) annual pay in the region's currency stated in `text`, or (None, None). An "up to" gives max only."""
    region = region or packs.active().region
    t = " ".join((text or "").split())[:20000]
    if not t:
        return None, None
    cur = region.salary["currency"]
    for rx, kind in _patterns(region):
        for m in rx.finditer(t):
            g = m.groups()
            if kind == "lakh_range":
                lo, hi = _amount(g[0]) * 100_000, _amount(g[1]) * 100_000
                interval = "yearly"
            elif kind == "lakh_upto":
                lo, hi, interval = None, _amount(g[0]) * 100_000, "yearly"
            elif kind == "lakh_stated":
                lo = hi = _amount(g[0]) * 100_000
                interval = "yearly"
            elif kind == "range":
                lo, hi = _amount(g[0]) * (1000 if g[1] else 1), _amount(g[2]) * (1000 if g[3] else 1)
                interval = _period(g[4])
                if interval is None and lo < 1000:  # "₹5 - 10" with no unit: not pay
                    continue
            elif kind == "upto":
                lo, hi, interval = None, _amount(g[0]) * (1000 if g[1] else 1), _period(g[2])
            else:  # a single figure counts only with a stated period ("₹25,000 per month")
                if not g[2]:
                    continue
                lo = hi = _amount(g[0]) * (1000 if g[1] else 1)
                interval = _period(g[2])
            yearly = [None if v is None else region.annual_salary(v, cur, interval) for v in (lo, hi)]
            if any((v is None) != (raw is None) for v, raw in zip(yearly, (lo, hi))):
                continue  # out of the sane range: a revenue figure, a typo
            lo, hi = yearly
            if lo is not None and hi is not None and lo > hi:
                lo, hi = hi, lo
            return lo, hi
    return None, None


def parse_amount(text, region=None) -> float | None:
    """What you typed as your pay ("6.5 LPA", "6.5", "₹6,50,000", "650000") as an annual amount. In a lakh region
    small numbers are lakhs."""
    region = region or packs.active().region
    m = re.search(r"\d[\d,]*(?:\.\d+)?", str(text or ""))
    if not m:
        return None
    v = float(m.group(0).replace(",", ""))
    if str(region.salary.get("unit_label", "")).upper() == "LPA" and v < 1000:
        return v * 100_000
    return v


def annual(job: dict, region=None) -> tuple[float | None, float | None]:
    """A job's pay as annual (min, max) in the region's currency: the board's figure, else the description's."""
    region = region or packs.active().region
    lo, hi, cur, per = (job.get(k) for k in ("min_amount", "max_amount", "currency", "interval"))
    got = [region.annual_salary(v, cur, per) if v is not None else None for v in (lo, hi)]
    if any(v is not None for v in got):
        return got[0], got[1]
    return _num(job.get("est_min")), _num(job.get("est_max"))


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f > 0 else None
