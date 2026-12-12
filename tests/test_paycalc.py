import pandas as pd

from jobfinder import paycalc as pc


def test_income_tax_new_regime_fy_2026_27():
    assert pc.income_tax(1_275_000) == 0                       # 12.75L gross: 12L taxable after ₹75k, rebate
    assert pc.income_tax(1_285_000) == round(10_000 * 1.04)     # marginal relief: tax capped at income above 12L
    # 13.75L gross -> 13L taxable: 20k + 40k + 15k = 75k slab tax, less than the 1L above 12L, plus 4% cess
    assert pc.income_tax(1_375_000) == 78_000
    # 20L gross -> 19.25L taxable: 20k + 40k + 60k + 65k = 1.85L
    assert pc.income_tax(2_000_000) == 192_400
    assert pc.income_tax(0) == 0


def test_breakdown_adds_up_and_inverse_round_trips():
    b = pc.breakdown(1_200_000)
    assert b["fixed"] == 1_200_000 and b["income_tax"] == 0   # gross after PF and gratuity stays under 12.75L
    assert abs(b["basic"] - 0.5 * (b["fixed"] - b["employer_pf"] - b["gratuity"])) <= 2  # basic: half of the rest
    assert abs(b["employer_pf"] + b["gratuity"] + b["gross"] - b["fixed"]) <= 2
    assert 84_000 < b["monthly_in_hand"] < 88_000
    for ctc in (350_000, 1_200_000, 2_400_000):
        a = pc.Assumptions(variable_share=0.1, pf="capped")
        assert abs(pc.ctc_for_monthly(pc.breakdown(ctc, a)["monthly_in_hand"], a) - ctc) <= 1_000


def test_assumptions_move_the_answer_the_right_way():
    base = pc.breakdown(1_800_000)["monthly_in_hand"]
    assert pc.breakdown(1_800_000, pc.Assumptions(pf="capped"))["monthly_in_hand"] > base   # less PF deducted
    assert pc.breakdown(1_800_000, pc.Assumptions(variable_share=0.2))["monthly_in_hand"] < base
    assert pc.breakdown(1_800_000, pc.Assumptions(professional_tax=0))["monthly_in_hand"] == base + round(2500 / 12)
    a = pc.Assumptions.from_form({"basic_pct": "40", "pf": "none", "gratuity": "0", "variable_pct": "999", "pt": "x"})
    assert (a.basic_share, a.pf, a.gratuity_in_ctc, a.variable_share, a.professional_tax) == (0.4, "none", False, 0.5, 2500)


def test_market_quartiles_from_postings_you_qualify_for():
    rows = [{"min_amount": v * 100_000, "currency": "INR", "interval": "yearly", "exp_min": e}
            for v, e in [(4, 0), (5, 0), (6, 1), (7, 1), (8, 2), (9, 2), (10, 2), (11, 1), (40, 8)]]
    m = pc.market(pd.DataFrame(rows), years=2)
    assert m["n"] == 8 and m["median"] == 800_000 and m["p25"] == 600_000 and m["p75"] == 900_000
    assert pc.market(pd.DataFrame(rows[:5]), years=2) is None
    assert pc.lpa(650_000) == "6.5 LPA" and pc.lpa(1_200_000) == "12 LPA"
    assert [pc.inr(v) for v in (0, 999, 1000, 650_000, 12_345_678)] == ["₹0", "₹999", "₹1,000", "₹6,50,000", "₹1,23,45,678"]
