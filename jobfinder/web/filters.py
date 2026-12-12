"""Template filters, also used by the JSON API."""
import re
from urllib.parse import quote_plus, urlparse


def safe_url(u):
    return u if isinstance(u, str) and urlparse(u).scheme in ("http", "https") else "#"


def plain(text):
    """Scraped descriptions carry markdown; show them as clean text."""
    text = re.sub(r"\*\*|__|\\", "", text or "")
    return re.sub(r"(?m)^(\s*)[*+-]\s+", r"\1- ", text)


def money(v):
    try:
        return f"{float(v):,.0f}"
    except (TypeError, ValueError):
        return str(v)


def pay(job) -> str:
    """A job's salary for display in the active region's style; empty when the posting has none."""
    from .. import packs
    get = job.get
    return packs.active().region.pay_text(get("min_amount"), get("max_amount"), get("currency"), get("interval")) or ""


def apply_link(job) -> str:
    """Where Apply goes: the company's own application page when a board gave it, else the posting."""
    direct = job.get("apply_url")
    return safe_url(direct if isinstance(direct, str) and direct else job.get("job_url"))


def careers_search(job) -> str:
    """A web search for the role on the company's own careers site (LinkedIn hides that link from guests)."""
    return "https://www.google.com/search?q=" + quote_plus(f'{job.get("company") or ""} careers "{job.get("title") or ""}"')


def applicants(n) -> str:
    """56 -> "56 applicants"; 0 -> "under 25 applicants"; 201 -> "200+ applicants"; unknown -> ""."""
    try:
        n = int(float(n))
    except (TypeError, ValueError):
        return ""
    return "under 25 applicants" if n == 0 else "200+ applicants" if n > 200 else f"{n} applicants"
