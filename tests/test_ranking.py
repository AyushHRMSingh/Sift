"""Ranking: weighted skills, pay read from descriptions, resume similarity, title fit, learning from swipes, and
hiding jobs by title words."""
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from jobfinder import learn, matching, packs, salary, similarity, skills, store
from jobfinder.web import filters
from jobfinder.web.app import app
from tests.conftest import make_jobs

LOGIN = {"username": "admin", "password": "test-pass"}
TODAY = pd.Timestamp.now().normalize()


def queue(con):
    return matching.ranked(store.load(con, "new", description=False), matching.Profile(con))


# ------------------------------------------------------------------ Indeed locations
def test_state_only_locations_count_for_the_searched_city():
    region = packs.active().region
    assert region.city_matches("KA, India", "Bangalore")          # Indeed gives only the state
    assert region.city_matches("MH, India", "Pune") and region.city_matches("Maharashtra, India", "Mumbai")
    assert not region.city_matches("MH, India", "Bangalore")      # wrong state
    assert not region.city_matches("Mysuru, KA, India", "Bangalore")  # another city in the state
    assert not region.city_matches("India", "Pune")


# ------------------------------------------------------------------ weighted skills
def test_skill_weight_depends_on_where_the_posting_names_it():
    desc = ("## Requirements\n- 2+ years with Python and Django\n- Strong SQL\n\n## Nice to have\n- Docker\n- AWS\n\n"
            "## Benefits\n- Health cover. Experience with Redis is a plus.\n")
    w = skills.weigh("Backend Engineer (Kafka)", desc)
    assert w == {"Kafka": 2.0, "Python": 1.0, "Django": 1.0, "SQL": 1.0, "Docker": 0.5, "AWS": 0.5, "Redis": 0.5}
    assert skills.weigh("Developer", "Python is required. Python is a plus too.")["Python"] == 1.0  # required wins


def test_weighted_match_counts_core_skills_more(con):
    store.upsert(con, make_jobs(
        {"job_url": "https://x/core", "title": "Python Developer", "description": "Python, SQL. Nice to have: Kafka, Redis. " * 3},
        {"job_url": "https://x/side", "title": "Java Developer", "description": "Java, SQL. Nice to have: Python, Redis. " * 3}))
    store.save_profile(con, "", ["Python", "SQL"])
    df = skills.add_match(store.load(con, "new", description=False), ["Python", "SQL"]).set_index("job_url")
    assert df.loc["https://x/core", "match_%"] > df.loc["https://x/side", "match_%"]
    assert df.loc["https://x/side", "missing"][0] == "Java"  # the title skill you lack comes first


# ------------------------------------------------------------------ pay from descriptions
@pytest.mark.parametrize("text, expected", [
    ("CTC: 8-12 LPA", (800_000, 1_200_000)),
    ("Salary: ₹6,00,000 - ₹8,00,000 per annum", (600_000, 800_000)),
    ("Rs. 40,000 - 60,000 /month", (480_000, 720_000)),
    ("Stipend ₹25,000 per month", (300_000, 300_000)),
    ("upto 15 LPA", (None, 1_500_000)),
    ("compensation 4.5 to 6 lacs p.a.", (450_000, 600_000)),
    ("INR 900000 to 1200000", (900_000, 1_200_000)),
    ("3-5 years of experience, 200+ engineers, 5 lakh users", (None, None)),
    ("a 500 crore company with ₹1,200 revenue", (None, None)),
])
def test_pay_is_read_only_from_explicit_figures(text, expected):
    assert salary.from_text(text) == expected


def test_description_pay_is_stored_and_shown_when_the_board_has_none(con):
    store.upsert(con, make_jobs({"job_url": "https://x/1", "description": "Python developer. CTC 8-12 LPA. " * 3},
                                {"job_url": "https://x/2", "company": "Other", "description": "Python. CTC 8-12 LPA. " * 3,
                                 "min_amount": 500000, "max_amount": 600000, "currency": "INR", "interval": "yearly"}))
    j1, j2 = (store.get_job(con, u) for u in ("https://x/1", "https://x/2"))
    assert (j1["est_min"], j1["est_max"]) == (800000, 1200000)
    assert filters.pay(j1) == "₹8–12 LPA (from description)"
    assert filters.pay(j2) == "₹5–6 LPA"  # the board's own figure wins
    assert salary.annual(j1) == (800000, 1200000)


def test_pay_below_your_current_ctc_ranks_lower(con):
    store.upsert(con, make_jobs({"job_url": "https://x/low", "description": "Python Django. CTC 3-4 LPA. " * 3},
                                {"job_url": "https://x/fine", "company": "Fine", "description": "Python Django. CTC 9-12 LPA. " * 3}))
    store.save_profile(con, "", ["Python", "Django"])
    store.set_kv(con, "answers", {"current_ctc": "6 LPA", "expected_ctc": "9 LPA"})
    q = queue(con).set_index("job_url")
    assert q.loc["https://x/low", "pay_adj"] < 0 < q.loc["https://x/fine", "pay_adj"]
    assert queue(con)["job_url"].tolist() == ["https://x/fine", "https://x/low"]
    assert "pays less than you earn now" in matching.reasons(q.loc["https://x/low"])


# ------------------------------------------------------------------ resume similarity
def test_resume_similarity_prefers_postings_about_your_kind_of_work(con):
    resume = "Backend engineer. Built payment reconciliation services and ledger APIs in Python on Postgres and Kafka."
    store.save_profile(con, resume, ["Python"])
    store.upsert(con, make_jobs(
        {"job_url": "https://x/pay", "title": "Python Developer",
         "description": "Build payment and ledger reconciliation services in Python. Postgres, Kafka. " * 2},
        {"job_url": "https://x/ml", "title": "Python Developer", "company": "Vision",
         "description": "Train computer vision models for retail shelf images in Python with PyTorch. " * 2}))
    assert similarity.refresh(con) == 2
    sims = {u: store.get_job(con, u)["resume_sim"] for u in ("https://x/pay", "https://x/ml")}
    assert sims["https://x/pay"] > sims["https://x/ml"] > 0
    assert similarity.refresh(con) == 0  # nothing new
    store.upsert(con, make_jobs({"job_url": "https://x/new", "company": "New", "description": "Ledger services in Python. " * 3}))
    assert similarity.refresh(con) == 1  # only the new one
    store.save_profile(con, resume + " Also Rust.", ["Python"])
    assert similarity.refresh(con) == 3  # a new resume rescores everything
    q = queue(con).set_index("job_url")
    assert q.loc["https://x/pay", "resume_pct"] > q.loc["https://x/ml", "resume_pct"]


# ------------------------------------------------------------------ title fit
def test_title_fit_uses_your_searches_and_title_skills(con):
    store.set_kv(con, "scan_config", {"queries": ["python developer", "backend developer"]})
    store.save_profile(con, "", ["Python"])
    store.upsert(con, make_jobs({"job_url": "https://x/a", "title": "Python Backend Developer"},
                                {"job_url": "https://x/b", "title": ".NET Developer", "description": "C# .NET. " * 10},
                                {"job_url": "https://x/c", "title": "QA Automation Engineer", "description": "Selenium. " * 10}))
    q = queue(con).set_index("job_url")
    assert q.loc["https://x/a", "title_fit"] == 100
    assert q.loc["https://x/b", "title_fit"] < q.loc["https://x/a", "title_fit"]  # half the search, none of the skill
    assert q.loc["https://x/c", "title_fit"] == 0


# ------------------------------------------------------------------ learning from swipes
def _swiped(con, n, title, desc, status, start):
    rows = [{"job_url": f"https://x/{start + i}", "title": title, "company": f"Co{start + i}", "description": desc}
            for i in range(n)]
    store.upsert(con, make_jobs(*rows))
    for r in rows:
        store.set_status(con, r["job_url"], status, swipe=True)


def test_the_queue_learns_from_what_you_save_and_pass(con):
    store.save_profile(con, "", ["Python", "Java"])
    assert learn.model(con) is None  # nothing to learn from yet
    _swiped(con, 12, "Python Developer", "Python Django services. " * 4, "saved", 0)
    assert learn.model(con) is None  # only yes answers: not enough
    _swiped(con, 12, "Java Developer", "Java Spring services. " * 4, "rejected", 100)
    m = learn.model(con)
    assert m and m.n_yes == 12 and m.n_no == 12
    store.upsert(con, make_jobs(
        {"job_url": "https://x/new-java", "title": "Java Developer", "company": "N1", "description": "Java Spring. Python. " * 4},
        {"job_url": "https://x/new-py", "title": "Python Developer", "company": "N2", "description": "Python Django. Java. " * 4}))
    q = queue(con).set_index("job_url")
    assert q.loc["https://x/new-py", "liked"] > 70 > 30 > q.loc["https://x/new-java", "liked"]
    assert queue(con)["job_url"].tolist() == ["https://x/new-py", "https://x/new-java"]  # same skill match otherwise
    assert matching.reasons(q.loc["https://x/new-py"]) == ["like jobs you saved"]
    assert learn.model(con) is m  # cached until you swipe again


def test_worth_blends_the_scores_it_has():
    df = pd.DataFrame({"match_%": [80, 80, None], "liked": [90, None, None], "title_fit": [None, None, None]})
    w = matching.worth(df)
    assert w[0] == pytest.approx((80 * .45 + 90 * .25) / .70) and w[1] == 80 and w[2] == 50


# ------------------------------------------------------------------ hiding jobs by title words
def test_title_words_follow_skill_patterns_or_stand_alone():
    titles = pd.Series([".NET Developer", "ASP.NET Core Engineer", "DotNet Developer", "Java Developer",
                        "JavaScript Developer", "SAP ABAP Developer", "Sapient Engineer", "Python Developer"])
    hidden = skills.title_blocked(titles, [".Net", "java", "SAP"]).tolist()
    assert hidden == [True, True, True, True, False, True, False, False]
    assert not skills.title_blocked(titles, []).any()


def test_hidden_title_words_leave_the_queue_lists_and_counts_but_not_applications(con):
    store.upsert(con, make_jobs({"job_url": "https://x/net", "title": ".NET Developer"},
                                {"job_url": "https://x/java", "title": "Java Backend Developer"},
                                {"job_url": "https://x/js", "title": "JavaScript Developer"},
                                {"job_url": "https://x/applied", "title": "Java Developer"},
                                {"job_url": "https://x/saved", "title": "Senior-ish .NET Engineer"}))
    store.set_status(con, "https://x/applied", "applied")
    store.set_status(con, "https://x/saved", "saved")
    assert store.set_blocked_terms(con, [".Net", "java", "JAVA", " ", "dotnet"]) == [".Net", "java", "dotnet"]
    assert queue(con)["job_url"].tolist() == ["https://x/js"]
    c = store.counts(con)
    assert c["new"] == 1 and c["saved"] == 0 and c["applied"] == 1
    with TestClient(app, base_url="https://testserver") as client:
        client.post("/login", data=LOGIN)
        assert "Senior-ish" not in client.get("/saved").text
        assert "x/applied" in client.get("/saved?status=applied").text


def test_blocking_title_words_from_a_card_and_the_profile(con):
    store.upsert(con, make_jobs({"job_url": "https://x/1", "title": "Java Developer", "description": "Java Spring. " * 10},
                                {"job_url": "https://x/2", "title": "Python Developer"}))
    store.save_profile(con, "", ["Python"])
    with TestClient(app, base_url="https://testserver") as client:
        client.post("/login", data=LOGIN)
        cards = {j["url"]: j for j in client.post("/api/queue", json={"limit": 10}).json()["jobs"]}
        assert cards["https://x/1"]["title_skills"] == ["Java"] and isinstance(cards["https://x/1"]["why"], list)
        r = client.post("/block-title", data={"term": "Java"}, headers={"referer": "https://testserver/"},
                        follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/"
        assert [j["url"] for j in client.post("/api/queue", json={"limit": 10}).json()["jobs"]] == ["https://x/2"]
        page = client.get("/profile").text
        assert "Hidden job titles" in page and ">Java</textarea>" in page
        client.post("/profile/blocked-titles", data={"terms": ""})
        assert store.blocked_terms(con) == []
        assert len(client.post("/api/queue", json={"limit": 10}).json()["jobs"]) == 2
