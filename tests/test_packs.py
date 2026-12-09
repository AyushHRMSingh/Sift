import pandas as pd
import pytest

from jobfinder import packs, settings
from jobfinder.analysis import analyze


@pytest.fixture
def restore_packs():
    yield
    packs.configure(["software"], "india")


def test_builtin_packs_listed():
    assert "software" in packs.available("fields")
    assert "india" in packs.available("regions")


def test_bad_or_missing_pack_name_rejected():
    with pytest.raises(ValueError):
        packs.configure(["../etc/passwd"], "india")
    with pytest.raises(ValueError):
        packs.configure(["software"], "atlantis")


def test_user_pack_in_data_dir_merges_with_builtin(restore_packs):
    d = settings.DATA_DIR / "packs" / "fields"
    d.mkdir(parents=True, exist_ok=True)
    (d / "nursing.toml").write_text(
        "title_include = 'nurse|caregiver'\ntitle_exclude = ['head nurse']\nrole_words = ['nurse']\n"
        "queries = ['staff nurse']\n[skills]\n\"ICU\" = '\\bicu\\b'\n")
    try:
        ctx = packs.configure(["software", "nursing"], "india")
        assert "ICU" in ctx.field.skills and "Python" in ctx.field.skills
        assert ctx.field.title_include.search("Staff Nurse") and ctx.field.title_include.search("Python Developer")
        assert ctx.field.title_exclude.search("Head Nurse") and ctx.field.title_exclude.search("Senior Dev")
        assert ctx.field.queries[-1] == "staff nurse"
    finally:
        (d / "nursing.toml").unlink()


def test_salary_normalised_and_formatted_by_region():
    r = packs.active().region
    assert r.annual_salary(50_000, "INR") == 600_000      # monthly figure
    assert r.annual_salary(900_000, "USD") is None        # other currency left out
    assert r.salary_text(850_000) == "8.5 LPA"


def test_analysis_salary_section_uses_region_text():
    n = 20
    df = pd.DataFrame({"skills": [["Python"]] * n, "exp_min": [None] * n, "search_city": ["Pune"] * n,
                       "search_term": ["x"] * n, "min_amount": [800_000] * n, "currency": ["INR"] * n,
                       "date_posted": [pd.NaT] * n, "site": ["indeed"] * n, "has_desc": [True] * n})
    out = analyze(df, ["Python"], 0)
    assert out["salary_median_text"] == "8.0 LPA"
    assert out["pay"][0]["text"] == "8.0 LPA"
