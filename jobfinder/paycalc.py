"""Indian salary arithmetic for job applications: CTC to monthly in-hand pay and back.

An estimate, not payroll: every company splits CTC its own way. The assumptions that move the result most are
inputs with sensible defaults, and the page shows them next to the answer.

Rules used (new tax regime, FY 2026-27; Budget 2026 left FY 2025-26's slabs, standard deduction and rebate as they
were): slabs 0-4L nil, 4-8L 5%, 8-12L 10%, 12-16L 15%, 16-20L 20%, 20-24L 25%, above 30%; ₹75,000 standard
deduction for salaried people; no tax when taxable income is ₹12L or less (section 87A rebate), with marginal relief
just above; 4% health and education cess. Surcharge (above ₹50L) is included without its marginal relief.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

TAX_YEAR = "FY 2026-27, new tax regime"
SLABS = ((400_000, 0.0), (800_000, 0.05), (1_200_000, 0.10), (1_600_000, 0.15), (2_000_000, 0.20),
         (2_400_000, 0.25), (float("inf"), 0.30))
STANDARD_DEDUCTION = 75_000
REBATE_LIMIT = 1_200_000
CESS = 0.04
SURCHARGE = ((20_000_000, 0.25), (10_000_000, 0.15), (5_000_000, 0.10))  # new regime tops out at 25%
PF_RATE = 0.12
PF_WAGE_CEILING = 15_000      # monthly basic on which PF is compulsory; many employers contribute on the full basic
GRATUITY_RATE = 0.0481        # 15 days' basic per year of service / 26 working days / 12 months
LAKH = 100_000


@dataclass
class Assumptions:
    basic_share: float = 0.5      # basic pay as a share of fixed pay; the new labour codes push it to 50% or more
    pf: str = "full"              # "full": 12% of basic each side; "capped": on ₹15,000 basic (₹1,800/month); "none"
    gratuity_in_ctc: bool = True  # many offers count the gratuity provision inside CTC; it is paid only on leaving
    variable_share: float = 0.0   # share of CTC that is a bonus or performance pay, paid yearly or quarterly
    professional_tax: float = 2_500  # per year; up to about ₹2,500 in most states, nothing in some (e.g. Delhi)

    @classmethod
    def from_form(cls, form) -> "Assumptions":
        d = cls()
        get = lambda k, v: _num(form.get(k)) if _num(form.get(k)) is not None else v
        pf = str(form.get("pf") or d.pf)
        return cls(basic_share=min(max(get("basic_pct", d.basic_share * 100) / 100, 0.2), 1.0),
                   pf=pf if pf in ("full", "capped", "none") else d.pf,
                   gratuity_in_ctc=str(form.get("gratuity", "1")) not in ("0", "", "off"),
                   variable_share=min(max(get("variable_pct", d.variable_share * 100) / 100, 0.0), 0.5),
                   professional_tax=min(max(get("pt", d.professional_tax), 0.0), 5_000))


def _num(v) -> float | None:
    try:
        x = float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return x if x == x and x >= 0 else None


def income_tax(gross: float) -> float:
    """Yearly income tax with cess on a salary's gross taxable pay, new regime."""
    taxable = max(0.0, gross - STANDARD_DEDUCTION)
    tax, lower = 0.0, 0.0
    for upper, rate in SLABS:
        if taxable > lower:
            tax += (min(taxable, upper) - lower) * rate
        lower = upper
    if taxable <= REBATE_LIMIT:
        tax = 0.0
    else:
        tax = min(tax, taxable - REBATE_LIMIT)  # marginal relief: never more tax than income above ₹12L
    tax *= 1 + next((r for limit, r in SURCHARGE if taxable > limit), 0.0)
    return round(tax * (1 + CESS))


def breakdown(ctc: float, a: Assumptions | None = None) -> dict:
    """Where a yearly CTC goes, and the monthly in-hand pay it leaves."""
    a = a or Assumptions()
    variable = ctc * a.variable_share
    fixed = ctc - variable
    # basic is a share of fixed pay, and employer PF and gratuity are themselves charged to fixed CTC
    pf_rate = {"full": PF_RATE, "capped": 0.0, "none": 0.0}[a.pf]
    basic = a.basic_share * fixed / (1 + a.basic_share * (pf_rate + (GRATUITY_RATE if a.gratuity_in_ctc else 0)))
    if a.pf == "capped":
        employer_pf = PF_RATE * min(basic, PF_WAGE_CEILING * 12)
        basic = a.basic_share * (fixed - employer_pf) / (1 + a.basic_share * (GRATUITY_RATE if a.gratuity_in_ctc else 0))
    else:
        employer_pf = pf_rate * basic
    gratuity = GRATUITY_RATE * basic if a.gratuity_in_ctc else 0.0
    gross_fixed = fixed - employer_pf - gratuity
    employee_pf = employer_pf
    tax = income_tax(gross_fixed + variable)
    tax_fixed = tax * gross_fixed / (gross_fixed + variable) if gross_fixed + variable else 0.0
    yearly_in_hand = gross_fixed - employee_pf - a.professional_tax - tax_fixed
    r = lambda v: round(v)
    return {
        "ctc": r(ctc), "fixed": r(fixed), "variable": r(variable), "basic": r(basic),
        "employer_pf": r(employer_pf), "gratuity": r(gratuity), "gross": r(gross_fixed),
        "employee_pf": r(employee_pf), "professional_tax": r(a.professional_tax), "income_tax": r(tax),
        "monthly_in_hand": r(yearly_in_hand / 12), "variable_in_hand": r(variable - (tax - tax_fixed)),
        "pf_savings": r(employer_pf + employee_pf),  # goes to your PF account, not your bank: still yours
        "assumptions": asdict(a), "tax_year": TAX_YEAR,
    }


def ctc_for_monthly(monthly: float, a: Assumptions | None = None) -> float:
    """The yearly CTC that leaves `monthly` in hand under the same assumptions (inverse of breakdown)."""
    lo, hi = 0.0, 100_000_000.0
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if breakdown(mid, a)["monthly_in_hand"] < monthly else (lo, mid)
    return round(hi, -3)


def inr(rupees: float) -> str:
    """₹ with Indian digit grouping, as payslips and offer letters write it: 650000 -> ₹6,50,000."""
    n = str(abs(int(round(rupees))))
    head, tail = n[:-3], n[-3:]
    groups = [head[max(0, i - 2):i] for i in range(len(head), 0, -2)][::-1]
    return ("-" if rupees < 0 else "") + "₹" + ",".join(groups + [tail] if head else [tail])


def lpa(rupees: float) -> str:
    return f"{rupees / LAKH:,.2f}".rstrip("0").rstrip(".") + " LPA"


def market(df, years: float | None) -> dict | None:
    """Pay in scanned postings you are eligible for: quartiles in rupees a year. None with too few figures."""
    from . import packs, skills
    if df is None or not len(df):
        return None
    if years is not None and "exp_min" in df:
        df = df[df["exp_min"].isna() | (df["exp_min"] <= skills.reach(years))]
    region = packs.active().region
    pay = sorted(v for v in (region.annual_salary(r.get("min_amount"), r.get("currency"), r.get("interval"))
                             for r in df.to_dict("records")) if v)
    if len(pay) < 8:
        return None
    q = lambda p: pay[min(len(pay) - 1, int(p * (len(pay) - 1) + 0.5))]
    return {"n": len(pay), "p25": q(0.25), "median": q(0.5), "p75": q(0.75)}
