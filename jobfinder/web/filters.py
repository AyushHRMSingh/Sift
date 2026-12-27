"""Template filters, also used by the JSON API."""
import re
from urllib.parse import quote_plus, urlparse


def safe_url(u):
    return u if isinstance(u, str) and urlparse(u).scheme in ("http", "https") else "#"


# Section headings postings use. Boards often glue one to the text after it ("Role Description This is a..."),
# so `plain` puts each on its own line with a blank line before it.
HEADINGS = sorted([
    "about the job", "about the role", "about the company", "about the team", "about us", "about you",
    "company description", "company overview", "role description", "job description", "position description",
    "job summary", "role summary", "job overview", "role overview", "position overview", "overview",
    "the role", "the opportunity", "your role", "what you'll do", "what you will do", "what you'll bring",
    "what we're looking for", "what we are looking for", "what we offer", "why join us", "who you are",
    "qualifications", "preferred qualifications", "minimum qualifications", "basic qualifications",
    "required qualifications", "responsibilities", "key responsibilities", "roles and responsibilities",
    "roles & responsibilities", "job responsibilities", "duties", "requirements", "job requirements",
    "required skills", "key skills", "skills required", "skills desired", "desired skills", "preferred skills",
    "technical skills", "mandatory skills", "primary skills", "must have", "must have skills", "skills",
    "nice to have", "good to have", "good to have skills",
    "benefits", "perks", "perks and benefits", "how to apply",
], key=len, reverse=True)
_HEADING = re.compile(
    r"(?m)(?:^|(?<=[.!?])[ \t]+)[ \t]*"                                          # at a line start, or after a sentence
    r"(?P<h>(?i:" + "|".join(re.escape(h).replace(r"\ ", r"[ \t]+") for h in HEADINGS) + r"))"
    # then a colon, the line end, or a sentence: a short rest of line, or one ending in a colon,
    # is the heading going on ("Benefits To Help You Thrive")
    r"[ \t]*(?:(?P<colon>:)\s*|(?:\n\s*|$)|(?<=[ \t])(?=[A-Z0-9][^\n]{40})(?![^\n]*:[ \t]*$))")


def plain(text):
    """Scraped descriptions carry markdown; show them as clean text, each section heading on its own line."""
    text = re.sub(r"\*\*|__|\\", "", text or "")
    text = re.sub(r"(?m)^(\s*)[*+-]\s+", r"\1- ", text)
    text = _HEADING.sub(lambda m: f"\n\n{m['h']}{m['colon'] or ''}\n", text)
    text = re.sub(r"[ \t]+\n", "\n", text)       # markdown line breaks leave trailing spaces
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def money(v):
    try:
        return f"{float(v):,.0f}"
    except (TypeError, ValueError):
        return str(v)


def pay(job) -> str:
    """A job's salary for display in the active region's style; empty when the posting has none."""
    from .. import packs
    get = job.get
    region = packs.active().region
    shown = region.pay_text(get("min_amount"), get("max_amount"), get("currency"), get("interval"))
    if shown:
        return shown
    est = region.pay_text(get("est_min"), get("est_max"), region.salary["currency"], "yearly")
    return f"{est} (from description)" if est else ""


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
