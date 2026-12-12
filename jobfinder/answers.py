"""The answer bank: what Indian job applications ask again and again, saved once and copied with one tap, with plain
explanations of the terms. Stored as one JSON object under the key-value table's "answers" key."""
from __future__ import annotations

from . import store

# (key, label, placeholder, term explained, multi-line). Order = order on the page and on the copy chips.
FIELDS = (
    ("current_ctc", "Current CTC", "e.g. 6.5 LPA, or 0 (fresher)", "ctc", False),
    ("current_fixed", "Current fixed pay", "e.g. 6 LPA", "fixed", False),
    ("current_in_hand", "Current in-hand per month", "e.g. ₹42,000", "in_hand", False),
    ("expected_ctc", "Expected CTC", "e.g. 9 LPA", "expected", False),
    ("notice", "Notice period", "e.g. 30 days, or Immediate", "notice", False),
    ("total_exp", "Total experience", "e.g. 2 years", "experience", False),
    ("relevant_exp", "Relevant experience", "e.g. 1.5 years in backend development", "experience", False),
    ("current_location", "Current location", "e.g. Pune", None, False),
    ("relocate", "Willing to relocate", "e.g. Yes: Bengaluru, Hyderabad, Pune", None, False),
    ("work_mode", "Work mode", "e.g. Onsite or hybrid", None, False),
    ("linkedin", "LinkedIn", "https://linkedin.com/in/...", None, False),
    ("github", "GitHub", "https://github.com/...", None, False),
    ("portfolio", "Portfolio", "https://...", None, False),
    ("education", "Education", "e.g. B.Tech CSE, XYZ University, 2023, CGPA 8.4", None, False),
    ("why_change", "Why are you looking for a change?", "Two lines, honest, forward-looking", "why_change", True),
    ("about", "Tell us about yourself", "Three or four lines: what you do, one result, what you want next", None, True),
    ("why_company", "Why this company? (starter)", "A template you edit per company: 'I use / admire …'", None, True),
)
CHIPS = ("current_ctc", "expected_ctc", "notice", "total_exp", "linkedin", "github")  # shown on saved job cards

TERMS = {
    "ctc": ("CTC (cost to company)",
            "Everything the employer spends on you in a year: fixed pay, their PF contribution, gratuity, variable "
            "bonus, sometimes insurance and one-time bonuses. It is not what reaches your bank account: in-hand pay is "
            "often 70-90% of it, less the higher the CTC. Find it on your offer letter, appointment letter or salary revision letter (the "
            "'annual CTC' line); a payslip shows monthly pay, not CTC. Fresher? Write 0 or 'Fresher', and mention an "
            "internship stipend separately if you had one. Don't inflate it: many employers ask for payslips or bank "
            "statements before the offer, and a mismatch can end the offer."),
    "lpa": ("LPA",
            "Lakhs per annum: 1 lakh is ₹1,00,000, so 6.5 LPA is ₹6,50,000 a year. Forms differ: some want LPA, some "
            "the full figure in rupees, some a monthly amount. Read the label."),
    "fixed": ("Fixed vs variable pay",
              "Fixed pay arrives every month. Variable pay (performance bonus) is paid yearly or quarterly, and only "
              "if you and the company hit targets, so you may get less than 100% of it. When comparing offers, compare "
              "fixed pay first."),
    "in_hand": ("In-hand (take-home) pay",
                "What lands in your bank each month: fixed pay minus your PF contribution, professional tax and income "
                "tax (TDS). Your payslip shows it as 'net pay'. Use the calculator below to estimate it from a CTC, or "
                "a CTC from it."),
    "expected": ("Expected CTC",
                 "What you ask for. Base it on what the role pays (see 'What these jobs pay' below), not only on your "
                 "current pay. If a form forces a single number, give one you'd be happy to accept; in a conversation, "
                 "a range whose bottom is your real minimum. You can write 'Negotiable' where a form allows text, but "
                 "a number gets you past filters that compare it with the budget."),
    "notice": ("Notice period",
               "How long you must keep working after resigning, as written in your contract: commonly 30, 60 or 90 "
               "days in India. 'Serving notice' means you've already resigned; give your last working day (LWD). "
               "'Immediate joiner' means you can start within days: true if you're a fresher or between jobs. Some "
               "companies let you leave early by paying for the unserved days ('notice buyout'); some new employers "
               "reimburse it. Shorter notice often helps: many teams want someone within 30 days."),
    "experience": ("Total vs relevant experience",
                   "Total: all full-time work since graduating. Relevant: the part that matches this role. "
                   "Internships usually don't count towards total experience unless the posting says so; mention them "
                   "separately. Write years with one decimal (1.5) rather than '1 year 6 months' when a form wants a "
                   "number."),
    "pf": ("PF (provident fund)",
           "Retirement savings: 12% of your basic pay is taken from your salary each month, and your employer adds "
           "the same into your PF account. Both parts count in CTC, but neither reaches your bank account monthly; "
           "you can withdraw it later under EPFO rules. Some companies contribute on only ₹15,000 of basic "
           "(₹1,800 a month), which leaves more in hand."),
    "gratuity": ("Gratuity",
                 "A lump sum paid when you leave after about five years of service: 15 days' basic pay for each year "
                 "worked. Many offers include it in CTC (about 4.8% of basic) even though you only receive it if you "
                 "stay that long."),
    "basic": ("Basic pay, HRA, allowances",
              "Fixed pay is split into basic, house rent allowance (HRA) and other allowances. Basic matters because "
              "PF and gratuity are a share of it. The new labour codes push basic (with similar items) to at least "
              "half of pay, which means more PF and gratuity and slightly less in hand."),
    "pt": ("Professional tax",
           "A small state tax taken from salary: up to about ₹200 a month (₹2,500 a year) in states such as "
           "Karnataka, Maharashtra, Telangana and Tamil Nadu; none in some states such as Delhi."),
    "tax": ("Income tax (TDS)",
            "Your employer deducts it every month. Under the new regime (the default) for FY 2026-27 there is no tax "
            "if your yearly salary minus the ₹75,000 standard deduction is ₹12 lakh or less, so roughly up to 12.75 "
            "lakh gross. Above that, slabs of 15-30% apply. The old regime only makes sense with large deductions "
            "(home loan, 80C)."),
    "esop": ("ESOPs, RSUs, joining bonus",
             "Stock (ESOPs at startups, RSUs at listed companies) vests over years and may be worth a lot or nothing; "
             "don't count it as salary. A joining bonus is paid once, often with a clawback: you repay it if you leave "
             "within a year. Some companies quote CTC including these one-time items; ask for the fixed pay."),
    "why_change": ("'Why are you looking for a change?'",
                   "Keep it short and forward-looking: what you want to learn or own next, the kind of work or scale "
                   "you want. Don't criticise your current company. 'Better pay' is fine to say in a salary "
                   "discussion but rarely as the only reason."),
}


def load(con) -> dict:
    return store.get_kv(con, "answers") or {}


def save(con, form) -> dict:
    keys = {k for k, *_ in FIELDS}
    data = {k: str(form.get(k, "")).strip()[:2000] for k in keys}
    data = {k: v for k, v in data.items() if v}
    store.set_kv(con, "answers", data)
    return data


def chips(data: dict) -> list[tuple[str, str]]:
    """(label, value) pairs to copy from a job card, in a fixed order, only those filled in."""
    label = {k: lbl for k, lbl, *_ in FIELDS}
    return [(label[k], data[k]) for k in CHIPS if data.get(k)]
