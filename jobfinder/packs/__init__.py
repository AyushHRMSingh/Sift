"""Packs: everything specific to one career field or one country, kept in TOML files instead of code.

- Field packs (`packs/fields/*.toml`): skills, which job titles to keep, resume rules, default searches.
- Region packs (`packs/regions/*.toml`): cities, job-board settings, currency and salary rules, timezone.

Pick them with FIELDS=software,data (several are merged) and REGION=india in .env. Your own packs can go in
DATA_DIR/packs/fields/ and DATA_DIR/packs/regions/; a file there overrides a built-in one of the same name.
"""
import hashlib
import json
import os
import re
import tomllib
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

from .. import settings

BUILTIN = Path(__file__).parent
DEFAULT_FIELDS = ["software"]
DEFAULT_REGION = "india"


def _dirs(kind: str) -> list[Path]:
    return [settings.DATA_DIR / "packs" / kind, BUILTIN / kind]


def available(kind: str) -> list[str]:
    """Pack names of one kind ('fields' or 'regions')."""
    return sorted({p.stem for d in _dirs(kind) if d.is_dir() for p in d.glob("*.toml")})


def _read(kind: str, name: str) -> dict:
    if not re.fullmatch(r"[a-z0-9_-]+", name):
        raise ValueError(f"bad pack name {name!r}")
    for d in _dirs(kind):
        path = d / f"{name}.toml"
        if path.exists():
            return tomllib.loads(path.read_text())
    raise ValueError(f"no {kind[:-1]} pack {name!r} (have: {', '.join(available(kind))})")


@dataclass
class Field:
    """One or more field packs merged: lists are unioned in order, later packs win on the same skill."""
    names: list[str]
    skills: dict[str, str]
    title_include: re.Pattern
    title_exclude: re.Pattern | None
    role_words: str
    queries: list[str]
    default_queries: list[str]
    entry_queries_hint: str
    resume_links: list[dict]

    @classmethod
    def load(cls, names: list[str]) -> "Field":
        packs = [_read("fields", n) for n in names]
        union = lambda key: list(dict.fromkeys(x for p in packs for x in p.get(key, [])))
        exclude = union("title_exclude")
        links = {}
        for p in packs:
            links.update({link["name"]: link for link in p.get("resume_links", [])})
        return cls(
            names=names,
            skills={k: v for p in packs for k, v in p.get("skills", {}).items()},
            title_include=re.compile("|".join(f"(?:{p['title_include']})" for p in packs), re.I),
            title_exclude=re.compile("|".join(map(re.escape, exclude)), re.I) if exclude else None,
            role_words="(" + "|".join(map(re.escape, union("role_words"))) + ")",
            queries=union("queries"),
            default_queries=union("default_queries"),
            entry_queries_hint=" / ".join(p["entry_queries_hint"] for p in packs if p.get("entry_queries_hint")),
            resume_links=list(links.values()),
        )


@dataclass
class Region:
    name: str
    raw: dict = field(repr=False)

    @classmethod
    def load(cls, name: str) -> "Region":
        return cls(name, _read("regions", name))

    def __getattr__(self, key):
        try:
            return self.__dict__["raw"][key]
        except KeyError:
            raise AttributeError(key) from None

    @property
    def degree_re(self) -> re.Pattern:
        return re.compile(self.raw.get("degree_pattern", r"\b(bachelor|master|mba|phd|diploma)\b"), re.I)

    def city_matches(self, location: str, city: str) -> bool:
        """Whether a job's location is in the searched city. Some boards (Indeed) only give the state, as in
        "KA, India": that counts when it is the city's state (the board already searched around the city), but
        "Mysuru, KA, India" does not."""
        loc = (location or "").lower()
        aliases = {k.lower(): v for k, v in self.cities.items()}.get(city.lower(), [city.lower()])
        if any(a.lower() in loc for a in aliases):
            return True
        states = {k.lower(): v for k, v in self.raw.get("states", {}).items()}.get(city.lower())
        parts = [p.strip() for p in loc.split(",") if p.strip()]
        country = self.raw.get("country", "").lower()
        if parts and country and parts[-1] == country:
            parts = parts[:-1]
        return bool(states) and len(parts) == 1 and parts[0] in {s.lower() for s in states}

    def annual_salary(self, amount, currency, interval=None) -> float | None:
        """A posting's pay as an annual figure in the region's currency, or None if unusable.
        Uses the posting's pay period when the board gives one, else the region's monthly_below guess."""
        s = self.salary
        v = _num(amount)
        if v is None or (currency or s["currency"]) != s["currency"]:
            return None
        period = str(interval or "").lower()
        if period in ANNUAL_FACTOR:
            v *= ANNUAL_FACTOR[period]
        elif v < s.get("monthly_below", 0):
            v *= 12
        return v if s.get("annual_min", 0) <= v <= s.get("annual_max", float("inf")) else None

    def salary_text(self, annual: float) -> str:
        s = self.salary
        return f"{round(annual / s.get('unit', 1), 1)} {s.get('unit_label', s['currency'])}"

    def pay_text(self, lo, hi, currency, interval=None) -> str | None:
        """A posting's advertised pay for display, e.g. "₹8–12 LPA" or "$40–55 /hr". None when there is no salary.
        Pay in the region's currency is shown per year in its unit; other pay is shown as posted."""
        lo, hi = _num(lo), _num(hi)
        if lo is None and hi is None:
            return None
        s = self.salary
        currency = str(currency or s["currency"]).upper()
        if currency == s["currency"]:
            yearly = [None if v is None else self.annual_salary(v, currency, interval) for v in (lo, hi)]
            if all((v is None) == (raw is None) for v, raw in zip(yearly, (lo, hi))):
                unit = s.get("unit", 1)
                a, b = (None if v is None else f"{v / unit:,.1f}".removesuffix(".0") for v in yearly)
                return _range(s.get("symbol", ""), a, b, s.get("unit_label", currency))
        sym = CURRENCY_SYMBOLS.get(currency, "")
        per = PERIOD_LABELS.get(str(interval or "").lower(), "")
        a, b = (None if v is None else f"{v:,.0f}" for v in (lo, hi))
        return _range(sym, a, b, (per if sym else f"{currency} {per}").strip())


ANNUAL_FACTOR = {"yearly": 1, "monthly": 12, "weekly": 52, "daily": 260, "hourly": 2080}
PERIOD_LABELS = {"yearly": "/yr", "monthly": "/mo", "weekly": "/wk", "daily": "/day", "hourly": "/hr"}
CURRENCY_SYMBOLS = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "AUD": "A$", "CAD": "C$", "SGD": "S$"}


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f > 0 else None  # drops NaN, zero and negatives


def _range(sym: str, a: str | None, b: str | None, label: str) -> str:
    if a and b:
        body = f"{sym}{a}" if a == b else f"{sym}{a}–{b}"
    elif a:
        body = f"{sym}{a}+"
    else:
        body = f"up to {sym}{b}"
    return f"{body} {label}".strip()


@dataclass
class Context:
    field: Field
    region: Region

    @cached_property
    def version(self) -> str:
        """Changes whenever the skill dictionary changes, so stored jobs get re-tagged."""
        return hashlib.md5(json.dumps(self.field.skills, sort_keys=True).encode()).hexdigest()

    def scan_defaults(self) -> dict:
        return {"queries": self.field.default_queries, "cities": self.region.default_cities,
                "sites": self.region.default_sites}


_active: Context | None = None


def configure(fields: list[str] | None = None, region: str | None = None) -> Context:
    global _active
    fields = fields or [f.strip() for f in os.environ.get("FIELDS", "").split(",") if f.strip()] or DEFAULT_FIELDS
    region = region or os.environ.get("REGION", "").strip() or DEFAULT_REGION
    _active = Context(Field.load(fields), Region.load(region))
    return _active


def active() -> Context:
    return _active or configure()
