"""The port of OpenResume's parser. Expected results were checked against the live parser at
open-resume.com/resume-parser (Dec 2026): tests/fixtures/openresume-resume.pdf is OpenResume's own example resume."""
from pathlib import Path

from jobfinder import openresume as orx


def item(text):
    return orx.Item(text, 0, 0, 0, 0, "Helvetica")


def make_pdf(blocks) -> bytes:
    """Each block is one text object (BT..ET) of (x, y, text, bold) runs, Helvetica, WinAnsi-encoded."""
    esc = lambda t: t.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = " ".join("BT " + " ".join(f"/F{2 if bold else 1} 11 Tf 1 0 0 1 {x} {y} Tm ({esc(t)}) Tj"
                                     for x, y, t, bold in block) + " ET" for block in blocks).encode("cp1252")
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R /F2 6 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return out + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)


# ---- OpenResume's own unit tests (extract-resume-from-sections.test.ts)
def test_openresume_unit_tests():
    assert orx.match_only_letter_space_or_period(item("Leonardo W. DiCaprio")).group(0) == "Leonardo W. DiCaprio"
    assert orx.match_email(item("  hello@open-resume.org  ")).group(0) == "hello@open-resume.org"
    assert orx.match_phone(item("  (123)456-7890  ")).group(0) == "(123)456-7890"
    assert orx.match_url(item("  linkedin.com/in/open-resume  ")).group(0) == "linkedin.com/in/open-resume"
    assert not orx.match_url(item("hello@open-resume.org"))


def test_example_resume_matches_the_live_parser():
    r = orx.parse((Path(__file__).parent / "fixtures" / "openresume-resume.pdf").read_bytes())
    assert r["profile"] == {"name": "John Doe", "email": "hello@openresume.com", "phone": "123-456-7890",
                            "location": "NYC, NY", "url": "linkedin.com/in/john-doe",
                            "summary": "Software engineer obsessed with building exceptional products that people love"}
    assert [(w["company"], w["title"], w["date"]) for w in r["work"]] == [
        ("ABC Company", "Software Engineer", "May 2023 - Present"),
        ("DEF Organization", "Software Engineer Intern", "Summer 2022"),
        ("XYZ University", "Research Assistant", "Summer 2021")]
    assert r["work"][2]["descriptions"] == [
        "Devised a new NLP algorithm in text classification that results in 10% accuracy increase",
        "Compiled and presented research findings to a group of 20+ faculty and students"]
    e = r["education"][0]
    assert (e["school"], e["degree"], e["gpa"], e["date"]) == (
        "XYZ University", "Bachelor of Science in Computer Science - 3.8 GPA", "3.8", "Sep 2019 - May 2023")
    assert [(p["project"], p["date"]) for p in r["projects"]] == [("OpenResume", "Spring 2023")]
    assert r["skills"]["featured"] == ["HTML", "TypeScript", "CSS", "React", "Python", "C++"]
    assert r["sections"] == ["WORK EXPERIENCE", "EDUCATION", "PROJECT", "SKILLS"]


ROLE_RESUME = [[(72, 740, "ASHA RAO", True), (72, 724, "asha@example.com | +91 98765 43210 | github.com/asha", False),
                (72, 690, "EXPERIENCE", True),
                (72, 672, "Senior Software Developer · Acme Creative Garage (Mango Labs)", True),
                (470, 672, "July 2025 – present", False),
                (80, 658, "• Built a video pipeline in Python serving 2M requests a day", False),
                (72, 630, "Software Development Engineering Intern · Example Media", True),
                (470, 630, "May 2024 – Oct 2024", False), (80, 616, "• Wrote REST APIs in Django for 10k users", False),
                (72, 588, "EDUCATION", True), (72, 570, "Example Institute of Technology", True),
                (470, 570, "2020 – 2024", False), (72, 556, "B.Tech in Computer Science, CGPA 8.6", False),
                (72, 528, "SKILLS", True), (72, 512, "Python, Django, React, Docker, PostgreSQL", False)]]


def test_title_and_company_on_one_line_come_out_as_one_field():
    """Checked on open-resume.com with this exact PDF: both fields get the whole line, the +91 number and the
    CGPA out of 10 are not found."""
    r = orx.parse(make_pdf(ROLE_RESUME))
    w = r["work"][0]
    assert w["title"] == w["company"] == "Senior Software Developer · Acme Creative Garage (Mango Labs)"
    assert w["date"] == "July 2025 – present"
    assert r["profile"]["phone"] == "" and r["profile"]["email"] == "asha@example.com"
    assert r["education"][0]["gpa"] == "" and r["education"][0]["date"] == "2020 – 2024"


def test_each_text_object_starts_an_item_and_items_join_without_a_space():
    # Word-style PDFs draw runs in separate text objects. pdf.js keeps them apart, then OpenResume glues close items
    # back together without a space: the live site shows "Led groups of 9 junior highstudents" for La Verne's resume.
    first = "Led groups of 9 junior high"
    end = orx.read_pdf(make_pdf([[(72, 700, first, False)]]))[0].width + 72
    r = orx.parse(make_pdf([[(72, 740, "Leo Leopard", True)], [(72, 700, first, False)],
                            [(end + 2.6, 700, "students in discussion", False)]]))
    assert r["lines"][1] == ["Led groups of 9 junior highstudents in discussion"]
    one_object = orx.parse(make_pdf([[(72, 740, "Leo Leopard", True), (72, 700, first, False),
                                      (end + 2.6, 700, "students in discussion", False)]]))
    assert one_object["lines"][1] == ["Led groups of 9 junior high students in discussion"]  # a gap inside one is a space


def test_js_quirks_are_kept():
    assert orx.get_has_text("")(item("anything"))  # JS "x".includes("") is true
    assert orx._js_parse_float("3.8/4.0") == 3.8 and orx._js_num_str(8.0) == "8"
    assert orx._js_round(2.5) == 3 and orx._js_round(-2.5) == -2
    feats = orx.DATE_FEATURES
    assert orx.best_text([item("Jan 2023 - Mar 2024")], feats) == "Jan 2023 - Mar 2024"  # year scores
    assert [f(item("Jan")) for f, _ in feats[1:2]] == [False]  # "Jan" alone is not a month to it: "Janu" is
