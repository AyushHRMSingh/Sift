import pandas as pd

from jobfinder import ats


def make_pdf(lines, height=792) -> bytes:
    """A one-page PDF with each (x, y, text) drawn in Helvetica, y measured from the bottom."""
    esc = lambda t: t.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = "BT /F1 11 Tf " + " ".join(f"1 0 0 1 {x} {y} Tm ({esc(t)}) Tj" for x, y, t in lines) + " ET"
    objs = ["<< /Type /Catalog /Pages 2 0 R >>",
            "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 {height}] /Contents 4 0 R "
            "/Resources << /Font << /F1 5 0 R >> >> >>",
            f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = "%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out.encode("latin-1")))
        out += f"{i} 0 obj\n{o}\nendobj\n"
    xref = len(out.encode("latin-1"))
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n" + "".join(f"{o:010d} 00000 n \n" for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    return out.encode("latin-1")


BODY = [(72, 700, "Asha Rao"), (72, 650, "Experience"), (72, 630, "Software Engineer, Acme  Jun 2023 - Present"),
        (72, 610, "Built REST APIs in Python and Django serving 2M requests a day"), (72, 560, "Education"),
        (72, 540, "B.Tech Computer Science 2023"), (72, 500, "Skills"), (72, 480, "Python, Django, Docker, Git")]


def test_contact_in_the_header_band_is_lost_when_headers_are_stripped():
    pdf = make_pdf(BODY + [(72, 770, "asha@example.com  +91 98765 43210")])
    texts = ats.read(pdf)
    assert "asha@example.com" in texts["content"] and "asha@example.com" not in texts["no_edges"]
    rd = ats.compare(texts, "Asha Rao")
    lost = {x["field"]: x["readers"] for x in rd["lost"]}
    assert lost["Email"] == [ats.READERS["no_edges"]] and lost["Phone"] == [ats.READERS["no_edges"]]
    assert any("header or footer" in a for a in ats.advice(rd["lost"]))
    row = next(r for r in rd["rows"] if r["field"] == "'Experience' heading")
    assert all(row[k] for k in ats.READERS)


def test_contact_in_the_body_survives_every_reader():
    rd = ats.compare(ats.read(make_pdf(BODY + [(72, 680, "asha@example.com  +91 98765 43210")])), "Asha Rao")
    assert rd["lost"] == [] and ats.advice(rd["lost"]) == []


def test_strict_reader_drops_ligatures_and_icons():
    assert ats._strict("certiﬁed • Kubernetes ★ résumé") == "certied  Kubernetes  rsum"
    raw = "Skills\nﬂask expert, Python"
    modern = ats._modern(raw)
    assert modern == "Skills\nflask expert, Python"
    rd = ats.compare({"layout": modern, "content": modern, "no_edges": modern, "strict": ats._strict(raw)})
    assert any(x["field"].startswith("Skills: Flask") and x["readers"] == [ats.READERS["strict"]] for x in rd["lost"])


def _jobs(*specs):
    rows = []
    for i, (skills, desc, exp) in enumerate(specs):
        rows.append({"job_url": f"https://j/{i}", "title": "Developer", "skills": skills, "exp_min": exp,
                     "description": desc + " " + "x " * 120})
    return pd.DataFrame(rows)


def test_screen_counts_literal_spelling_knockouts_and_near_misses():
    resume = "Python developer. Built services with Django and NodeJS. MySQL, Git."
    spec = (["Python", "Django", "Node.js"], "We use Python, Django and Node.js daily.", None)
    jobs = _jobs(*[spec] * 6,
                 *[(["Python", "Docker", "Kubernetes"], "Python, Docker and Kubernetes.", None)] * 3,
                 *[(["Python", "Django"], "Python and Django.", 5)] * 2)
    r = ats.screen(resume, jobs, years=1)
    assert r["jobs"] == 11 and r["knocked"] == 2 and r["eligible"] == 9
    # 6 postings: Python + Django literal (2 of 3, need 2) -> pass; 3 postings: Python only (1 of 3) -> fail
    assert r["pass"] == 6 and r["pass_pct"] == 67
    assert r["respell"][0] == {"skill": "Node.js", "yours": "nodejs", "theirs": "node.js", "jobs": 6}
    assert {"skill": "Docker", "jobs": 3} in r["lifts"]
    assert ats.screen(resume, jobs.head(5)) is None  # too few postings to say anything


def test_keyword_match_is_whole_word():
    assert ats._has("i write javascript", "javascript") and not ats._has("i write javascript", "java")
    assert ats._has("c++ and c#", "c++") and not ats._has("c++ and c#", "c")


def test_resume_page_shows_readers_and_keyword_screens():
    from fastapi.testclient import TestClient
    from jobfinder import store
    from jobfinder.web.app import app
    from tests.conftest import make_jobs
    con = store.connect()
    store.upsert(con, make_jobs(*[{"job_url": f"https://j/{i}", "title": f"Backend Developer {i}",
                                   "description": "We need Python, Django and Node.js. " * 10} for i in range(12)]))
    con.close()
    pdf = make_pdf(BODY + [(72, 770, "asha@example.com  +91 98765 43210"), (72, 460, "NodeJS microservices")])
    with TestClient(app, base_url="https://testserver") as c:
        c.post("/login", data={"username": "admin", "password": "test-pass"})
        r = c.post("/resume/upload", files={"file": ("cv.pdf", pdf, "application/pdf")}, follow_redirects=False)
        assert r.status_code == 303 and "msg" not in r.headers["location"]
        page = c.get("/resume").text
    assert "How different hiring systems read it" in page and "Header &amp; footer stripped" in page
    assert "Keyword screens across 12 scanned postings" in page
    assert "postings write <b>node.js</b>" in page
