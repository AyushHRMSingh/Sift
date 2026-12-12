"""Wellfound (startup jobs): role-and-city listing pages and job pages, read from the data they embed.

A listing page (/role/l/<role>/<city>?page=N) carries its jobs and companies as Next.js/Apollo JSON; a job page carries
a schema.org JobPosting with the full description. Requests go through the same patient client as LinkedIn
(paced, refusals retried), so a refusal is waited out rather than ending the scan.
"""
import json
import re
from datetime import datetime, timezone

from markdownify import markdownify

from . import linkedin

BASE = "https://wellfound.com"
GAP = 3.0
PAGES = 3  # listing pages per role and city (~30 jobs each)

# Wellfound files jobs under a fixed set of roles. A search term maps to the first role whose words it contains,
# else to "software-engineer" (Sift's software field). Several terms often share a role: it is fetched once.
ROLES = (("full stack", "full-stack-engineer"), ("fullstack", "full-stack-engineer"), ("backend", "backend-engineer"),
         ("back end", "backend-engineer"), ("frontend", "frontend-engineer"), ("front end", "frontend-engineer"),
         ("react", "frontend-engineer"), ("angular", "frontend-engineer"), ("vue", "frontend-engineer"),
         ("devops", "devops-engineer"), ("sre", "devops-engineer"), ("cloud", "devops-engineer"),
         ("android", "mobile-engineer"), ("ios", "mobile-engineer"), ("flutter", "mobile-engineer"),
         ("mobile", "mobile-engineer"), ("machine learning", "machine-learning-engineer"),
         ("ml ", "machine-learning-engineer"), ("data scien", "data-scientist"), ("data engineer", "data-engineer"),
         ("qa", "qa-engineer"), ("test", "qa-engineer"))
CITY_SLUGS = {"bangalore": "bangalore", "bengaluru": "bangalore", "new delhi": "delhi", "gurgaon": "gurugram"}


def role_for(term: str) -> str:
    t = f" {term.lower()} "
    return next((slug for words, slug in ROLES if words in t), "software-engineer")


def city_slug(city: str) -> str:
    c = city.strip().lower()
    return CITY_SLUGS.get(c, re.sub(r"[^a-z0-9]+", "-", c).strip("-"))


_UNIT = {"k": 1e3, "l": 1e5, "cr": 1e7, "m": 1e6}
_CUR = {"₹": "INR", "$": "USD", "€": "EUR", "£": "GBP"}
_COMP = re.compile(r"([₹$€£])\s?([\d,.]+)\s?(k|l|cr|m)?\s*[–-]\s*[₹$€£]?\s?([\d,.]+)\s?(k|l|cr|m)?", re.I)


def parse_comp(text: str | None) -> dict:
    """"₹15L – ₹30L • 0.1%" -> 1.5M-3M INR a year. Plain figures ("₹60,000 – ₹80,000") keep no interval, so the
    region's monthly/annual rule decides."""
    m = _COMP.search(text or "")
    if not m:
        return {}
    sym, lo, u1, hi, u2 = m.groups()
    unit = (u2 or u1 or "").lower()
    num = lambda v, u: float(v.replace(",", "")) * _UNIT.get((u or unit).lower(), 1)
    return {"min_amount": num(lo, u1), "max_amount": num(hi, u2), "currency": _CUR.get(sym, sym),
            "interval": "yearly" if unit else None}


def _state(html: str) -> dict:
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        return {}
    try:
        return json.loads(m[1])["props"]["pageProps"]["apolloState"]["data"] or {}
    except (ValueError, KeyError, TypeError):
        return {}


def parse_listing(html: str) -> list[dict]:
    """Jobs on one listing page, with their company."""
    st = _state(html)
    company = {}
    for k, v in st.items():
        if k.startswith("StartupResult:"):
            for ref in v.get("highlightedJobListings") or []:
                company[ref.get("__ref")] = v.get("name")
    out = []
    for k, v in st.items():
        if not k.startswith("JobListingSearchResult:") or not v.get("id") or not v.get("title"):
            continue
        places = list(dict.fromkeys(v.get("locationNames") or []))
        posted = v.get("liveStartAt")
        out.append({
            "id": str(v["id"]), "job_url": f"{BASE}/jobs/{v['id']}-{v.get('slug') or 'job'}", "site": "wellfound",
            "title": v["title"], "company": company.get(k),
            "location": ", ".join(places) + (" (remote)" if v.get("remote") else ""),
            "date_posted": datetime.fromtimestamp(posted, timezone.utc).date().isoformat() if posted else None,
            "job_type": (v.get("jobType") or "").replace("-", "").replace("_", "") or None,
            "apply_mode": "wellfound",
            **parse_comp(v.get("compensation")),
        })
    return out


def parse_job(html: str) -> dict:
    """The job page's description (markdown, led by its experience requirement) from its schema.org JobPosting."""
    for m in re.finditer(r'<script type="application/ld\+json">(.*?)</script>', html, re.S):
        try:
            ld = json.loads(m[1])
        except ValueError:
            continue
        if ld.get("@type") != "JobPosting":
            continue
        desc = markdownify(ld.get("description") or "").strip()
        req = ld.get("experienceRequirements")
        months = req.get("monthsOfExperience") if isinstance(req, dict) else None
        if isinstance(months, (int, float)) and months > 0:  # stated outright; put it where the experience parser reads it
            desc = f"Experience: {months / 12:g}+ years\n\n{desc}"
        elif isinstance(req, str) and req.strip():
            desc = f"Experience: {req.strip()}\n\n{desc}"
        return {"description": desc or None}
    return {}


def search(client, term: str, city: str, n: int, days: float | None, seen_roles: set | None = None) -> list[dict]:
    """Up to `n` recent jobs for one search term in one city. Role pages already fetched this scan (`seen_roles`)
    are skipped. Raises linkedin.Blocked when Wellfound keeps refusing."""
    key = (role_for(term), city_slug(city))
    if seen_roles is not None:
        if key in seen_roles:
            return []
        seen_roles.add(key)
    cutoff = datetime.now(timezone.utc).timestamp() - days * 86400 if days else None
    jobs: list[dict] = []
    for page in range(1, PAGES + 1):
        try:
            r = client.get(f"{BASE}/role/l/{key[0]}/{key[1]}", {"page": page} if page > 1 else None)
        except linkedin.Blocked as e:
            raise linkedin.Blocked(str(e), jobs) from e
        found = parse_listing(r.text) if r is not None else []
        fresh = [j for j in found if not cutoff or not j["date_posted"]
                 or datetime.fromisoformat(j["date_posted"]).replace(tzinfo=timezone.utc).timestamp() >= cutoff - 86400]
        jobs += fresh
        if len(jobs) >= n or len(found) < 20:  # listings are not sorted by date: old jobs don't mean the end
            break
    return jobs[:n]


def job(client, url: str) -> dict | None:
    r = client.get(url)
    return parse_job(r.text) if r is not None else None


def client(proxy=None, sleep=None):
    kw = {"sleep": sleep} if sleep else {}
    return linkedin.Client(proxy, gap=GAP, **kw)
