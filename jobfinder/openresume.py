"""OpenResume's resume parser, ported to Python.

Source: https://github.com/xitanggg/open-resume (src/app/lib/parse-resume-from-pdf, commit 4f8255a), AGPL-3.0.
This file is a derivative of that code and is licensed AGPL-3.0, like the rest of Sift.

OpenResume's parser is a published, open, rule-based ATS-style parser. Steps 2-4 below follow its code line by line,
its quirks included (a feature list that only knows "Present" with a capital P, month names matched by their first
four letters so "Jan" is missed, US-style phone numbers, bold detected from the font's name), because the point is
to show what this real parser gets, not what we wish it got. Where its JavaScript behaves in a non-obvious way
(String.includes(""), parseFloat, ties in the scoring) the Python copies that behaviour too.

Step 1 cannot be copied: OpenResume reads text with pdf.js. We rebuild pdf.js's text items from pdfminer's glyphs
using pdf.js's rules for when a run of glyphs becomes a new item (font change, a gap wider than 0.6 em, a line
change), so the items match pdf.js's in the common cases but may differ on unusual PDFs.
"""
from __future__ import annotations

import io
import re
import unicodedata
from dataclasses import dataclass, replace

# ------------------------------------------------------------------ step 1: read the PDF into text items (pdf.js)
# pdf.js text-content constants (src/core/evaluator.js), as multiples of the font size.
SPACE_IN_FLOW_MIN = 0.102  # a gap at least this wide is a word space
SPACE_IN_FLOW_MAX = 0.6    # a gap wider than this ends the item
NEGATIVE_SPACE_MAX = -0.2  # moving back further than this ends the item (or the line)


@dataclass
class Item:
    text: str
    x: float
    y: float
    width: float
    height: float
    font: str
    eol: bool = False


class _TextObject:
    """Marks where a text object (BT) begins in the content stream."""


def _glyphs(obj):
    from pdfminer.layout import LTChar, LTContainer
    for o in obj:
        if isinstance(o, (LTChar, _TextObject)):
            yield o
        elif isinstance(o, LTContainer):
            yield from _glyphs(o)


def _normalize(ch: str) -> str:
    """pdf.js folds compatibility characters such as the "ﬁ" ligature into plain letters."""
    return unicodedata.normalize("NFKC", ch) if "ﬀ" <= ch <= "ﭏ" else ch


def _pages(data: bytes):
    """Pages as drawn, in content-stream order. (pdfminer's extract_pages would run its own layout analysis and
    reorder the text; pdf.js does not.)"""
    from pdfminer.converter import PDFPageAggregator
    from pdfminer.pdfinterp import PDFPageInterpreter, PDFResourceManager
    from pdfminer.pdfpage import PDFPage
    class Interpreter(PDFPageInterpreter):
        def do_BT(self):
            super().do_BT()
            dev.cur_item._objs.append(_TextObject())

    rm = PDFResourceManager()
    dev = PDFPageAggregator(rm, laparams=None)
    interp = Interpreter(rm, dev)
    for page in PDFPage.get_pages(io.BytesIO(data)):
        interp.process_page(page)
        yield dev.get_result()


def read_pdf(data: bytes) -> list[Item]:
    items: list[Item] = []
    for page in _pages(data):
        cur: Item | None = None
        prev = None  # last glyph drawn (spaces skipped): (x_end, baseline, size, font)

        def flush(eol=False):
            nonlocal cur
            if cur is not None:
                cur.eol = eol
                items.append(cur)
            elif eol and items and not items[-1].eol:
                items[-1].eol = True
            cur = None

        for g in _glyphs(page):
            if isinstance(g, _TextObject):
                flush()  # pdf.js starts a new item with every text object (BT)
                continue
            ch = _normalize(g.get_text())
            x, y, size, font = g.x0, round(g.matrix[5], 2), round(g.size, 2), g.fontname
            if not ch.strip():
                continue  # pdf.js skips space glyphs; the gap they leave decides spacing below
            if prev is not None:
                psize = prev[2]
                adv_x, adv_y = x - prev[0], y - prev[1]
                if abs(adv_y) > psize or (adv_x < NEGATIVE_SPACE_MAX * psize and abs(adv_y) > 0.5 * psize):
                    flush(eol=True)
                elif font != prev[3] or size != psize:
                    flush()  # pdf.js ends the item on every font change
                elif adv_x < NEGATIVE_SPACE_MAX * psize or adv_x > SPACE_IN_FLOW_MAX * psize:
                    flush()
                elif adv_x >= SPACE_IN_FLOW_MIN * psize and cur is not None:
                    cur.text += " "
            prev = (g.x1, y, size, font)
            if cur is None:
                cur = Item(ch, x, y, g.x1 - x, size, font)
            else:
                cur.text += ch
                cur.width = g.x1 - cur.x
        flush()  # pdf.js does not mark the last item of a page as the end of a line
    # pdf.js reads "-" as "-\xad‐" in some PDFs; OpenResume reverts it
    return [replace(i, text=i.text.replace("-\xad‐", "-")) for i in items if i.eol or i.text.strip()]


# ------------------------------------------------------------------ step 2: group text items into lines
BULLET_POINTS = ["⋅", "∙", "🞄", "•", "⦁", "⚫︎", "●", "⬤", "⚬", "○"]


def _typical_char_width(items: list[Item]) -> float:
    items = [i for i in items if i.text.strip()]
    heights: dict[float, int] = {}
    fonts: dict[str, int] = {}
    common_h, h_max, common_f, f_max = 0.0, 0, "", 0
    for i in items:
        heights[i.height] = heights.get(i.height, 0) + 1
        if heights[i.height] > h_max:
            common_h, h_max = i.height, heights[i.height]
        fonts[i.font] = fonts.get(i.font, 0) + len(i.text)
        if fonts[i.font] > f_max:
            common_f, f_max = i.font, fonts[i.font]
    common = [i for i in items if i.font == common_f and i.height == common_h]
    chars = sum(len(i.text) for i in common)
    return sum(i.width for i in common) / chars if chars else float("nan")


def _should_add_space(left: str, right: str) -> bool:
    end, start = left[-1:], right[:1]
    return (end in [":", ",", "|", ".", *BULLET_POINTS] and start != " ") or \
        (end != " " and start in ["|", *BULLET_POINTS])


def group_into_lines(items: list[Item]) -> list[list[Item]]:
    lines: list[list[Item]] = []
    line: list[Item] = []
    for item in items:
        if item.eol:
            if item.text.strip():
                line.append(replace(item))
            lines.append(line)
            line = []
        elif item.text.strip():
            line.append(replace(item))
    if line:
        lines.append(line)
    typical = _typical_char_width([i for ln in lines for i in ln])
    for line in lines:
        for i in range(len(line) - 1, 0, -1):
            cur, left = line[i], line[i - 1]
            if cur.x - (left.x + left.width) <= typical:  # NaN compares False, as in JS
                if _should_add_space(left.text, cur.text):
                    left.text += " "
                left.text += cur.text
                left.width = cur.x + cur.width - left.x
                del line[i]
    return lines


# ------------------------------------------------------------------ features (common-features.ts)
def is_bold(i: Item) -> bool:
    return "bold" in i.font.lower()


def has_letter(i: Item) -> bool:
    return re.search(r"[a-zA-Z]", i.text) is not None


def has_number(i: Item) -> bool:
    return re.search(r"[0-9]", i.text) is not None


def has_comma(i: Item) -> bool:
    return "," in i.text


def get_has_text(text: str):
    return lambda i: text in i.text  # "" is in every string, as with JS includes("")


def has_only_letters_spaces_ampersands(i: Item) -> bool:
    return re.fullmatch(r"[A-Za-z\s&]+", i.text) is not None


def has_letter_and_is_all_upper(i: Item) -> bool:
    return has_letter(i) and i.text.upper() == i.text


MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]
SEASONS = ["Summer", "Fall", "Spring", "Winter"]
DATE_FEATURES = [
    (lambda i: re.search(r"(?:19|20)\d{2}", i.text) is not None, 1),
    (lambda i: any(m in i.text or m[:4] in i.text for m in MONTHS), 1),
    (lambda i: any(s in i.text for s in SEASONS), 1),
    (lambda i: "Present" in i.text, 1),
    (has_comma, -1),
]


# ------------------------------------------------------------------ feature scoring (feature-scoring-system.ts)
def _scores(items: list[Item], features) -> list[dict]:
    scores = [{"text": i.text, "score": 0, "match": False} for i in items]
    for idx, item in enumerate(items):
        for feature in features:
            has, score, matching = (*feature, False)[:3]
            result = has(item)
            if not result:
                continue
            text = item.text
            if matching and isinstance(result, re.Match):
                text = result.group(0)
            elif matching and isinstance(result, list):
                text = result[0]
            if item.text == text:
                scores[idx]["score"] += score
                if matching:
                    scores[idx]["match"] = True
            else:
                scores.append({"text": text, "score": score, "match": True})
    return scores


def best_text(items: list[Item], features, empty_if_not_positive=True, concat_ties=False) -> str:
    scores = _scores(items, features)
    best: list[str] = []
    high = float("-inf")
    for s in scores:
        if s["score"] >= high:
            if s["score"] > high:
                best = []
            best.append(s["text"])
            high = s["score"]
    if empty_if_not_positive and high <= 0:
        return ""
    if not concat_ties:
        return best[0] if best else ""
    return " ".join(t.strip() for t in best)


# ------------------------------------------------------------------ step 3: group lines into sections
PROFILE = "profile"
SECTION_KEYWORDS = ["experience", "education", "project", "skill", "job", "course", "extracurricular", "objective",
                    "summary", "award", "honor", "project"]


def _is_section_title(line: list[Item], n: int) -> bool:
    if n < 2 or len(line) != 1:
        return False
    item = line[0]
    if is_bold(item) and has_letter_and_is_all_upper(item):
        return True
    text = item.text.strip()
    return (len([w for w in text.split(" ") if w != "&"]) <= 2 and has_only_letters_spaces_ampersands(item)
            and re.match(r"[A-Z]", text[:1]) is not None and any(k in text.lower() for k in SECTION_KEYWORDS))


def group_into_sections(lines: list[list[Item]]) -> dict[str, list[list[Item]]]:
    sections: dict[str, list[list[Item]]] = {}
    name, cur = PROFILE, []
    for n, line in enumerate(lines):
        if _is_section_title(line, n):
            sections[name] = list(cur)
            name, cur = line[0].text.strip(), []
        else:
            cur.append(line)
    if cur:
        sections[name] = list(cur)
    return sections


def section_lines(sections, keywords) -> list[list[Item]]:
    for name, lines in sections.items():
        if any(k in name.lower() for k in keywords):
            return lines
    return []


# ------------------------------------------------------------------ subsections and bullet points
def _subsections(lines, is_new) -> list[list[list[Item]]]:
    subs, sub = [], []
    for n, line in enumerate(lines):
        if n and is_new(line, lines[n - 1]):
            subs.append(sub)
            sub = []
        sub.append(line)
    if sub:
        subs.append(sub)
    return subs


def divide_into_subsections(lines: list[list[Item]]) -> list[list[list[Item]]]:
    gaps: dict[int, int] = {}
    common, most = 0, 0
    ys = [ln[0].y for ln in lines]
    for n in range(1, len(ys)):
        gap = _js_round(ys[n - 1] - ys[n])
        gaps[gap] = gaps.get(gap, 0) + 1
        if gaps[gap] > most:
            common, most = gap, gaps[gap]
    threshold = common * 1.4
    subs = _subsections(lines, lambda ln, prev: _js_round(prev[0].y - ln[0].y) > threshold)
    if len(subs) == 1:
        subs = _subsections(lines, lambda ln, prev: not is_bold(prev[0]) and is_bold(ln[0])
                            and ln[0].text not in BULLET_POINTS)
    return subs


def _js_round(v: float) -> int:
    import math
    return math.floor(v + 0.5)  # JS Math.round rounds halves up, Python's round() to even


def _first_bullet_line(lines) -> int | None:
    for n, line in enumerate(lines):
        if any(b in i.text for i in line for b in BULLET_POINTS):
            return n
    return None


def descriptions_line_idx(lines) -> int | None:
    idx = _first_bullet_line(lines)
    if idx is None:
        for n, line in enumerate(lines):
            if len(line) == 1 and len([w for w in re.split(r"\s", line[0].text) if re.fullmatch(r"[^0-9]+", w)]) >= 8:
                return n
    return idx


def _common_bullet(s: str) -> str:
    # OpenResume never raises its running maximum, so this returns the last bullet character seen, not the most
    # common one. Copied as is.
    counts = {b: 0 for b in BULLET_POINTS}
    found, top = BULLET_POINTS[0], 0
    for ch in s:
        if ch in counts:
            counts[ch] += 1
            if counts[ch] > top:
                found = ch
    return found


def bullet_points(lines) -> list[str]:
    if _first_bullet_line(lines) is None:
        return [" ".join(i.text for i in line) for line in lines]
    s = ""
    for i in (i for line in lines for i in line):
        if not s.endswith(" ") and not i.text.startswith(" "):
            s += " "
        s += i.text
    bullet = _common_bullet(s)
    if bullet in s:
        s = s[s.index(bullet):]
    return [t.strip() for t in s.split(bullet) if t.strip()]


# ------------------------------------------------------------------ step 4: extract the resume
def _js_parse_float(s: str) -> float:
    m = re.match(r"\s*([+-]?(?:\d+\.?\d*(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?|Infinity))", s)
    return float(m.group(1).replace("Infinity", "inf")) if m else float("nan")


def _js_num_str(v: float) -> str:
    return str(int(v)) if v == int(v) else repr(v)


# profile
def match_only_letter_space_or_period(i): return re.search(r"^[a-zA-Z\s\.]+$", i.text)
def match_email(i): return re.search(r"\S+@\S+\.\S+", i.text)
def _has_at(i): return "@" in i.text
def match_phone(i): return re.search(r"\(?\d{3}\)?[\s-]?\d{3}[\s-]?\d{4}", i.text)
def _has_parenthesis(i): return re.search(r"\([0-9]+\)", i.text) is not None
def match_city_and_state(i): return re.search(r"[A-Z][a-zA-Z\s]+, [A-Z]{2}", i.text)
def match_url(i): return re.search(r"\S+\.[a-z]+\/\S+", i.text)
def _url_http(i): return re.search(r"https?:\/\/\S+\.\S+", i.text)
def _url_www(i): return re.search(r"www\.\S+\.\S+", i.text)
def _has_slash(i): return "/" in i.text
def _has_4_words(i): return len(i.text.split(" ")) >= 4


NAME = [(match_only_letter_space_or_period, 3, True), (is_bold, 2), (has_letter_and_is_all_upper, 2), (_has_at, -4),
        (has_number, -4), (_has_parenthesis, -4), (has_comma, -4), (_has_slash, -4), (_has_4_words, -2)]
EMAIL = [(match_email, 4, True), (is_bold, -1), (has_letter_and_is_all_upper, -1), (_has_parenthesis, -4),
         (has_comma, -4), (_has_slash, -4), (_has_4_words, -4)]
PHONE = [(match_phone, 4, True), (has_letter, -4)]
LOCATION = [(match_city_and_state, 4, True), (is_bold, -1), (_has_at, -4), (_has_parenthesis, -3), (_has_slash, -4)]
URL = [(match_url, 4, True), (_url_http, 3, True), (_url_www, 3, True), (is_bold, -1), (_has_at, -4),
       (_has_parenthesis, -3), (has_comma, -4), (_has_4_words, -4)]
SUMMARY = [(_has_4_words, 4), (is_bold, -1), (_has_at, -4), (_has_parenthesis, -3), (match_city_and_state, -4, False)]


def extract_profile(sections) -> dict:
    items = [i for line in sections.get(PROFILE, []) for i in line]
    summary = best_text(items, SUMMARY, True, True)
    own = lambda k: " ".join(i.text for line in section_lines(sections, [k]) for i in line)
    return {"name": best_text(items, NAME), "email": best_text(items, EMAIL), "phone": best_text(items, PHONE),
            "location": best_text(items, LOCATION), "url": best_text(items, URL),
            "summary": own("summary") or own("objective") or summary}


# education
SCHOOLS = ["College", "University", "Institute", "School", "Academy", "BASIS", "Magnet"]
DEGREES = ["Associate", "Bachelor", "Master", "PhD", "Ph."]
def _has_school(i): return any(s in i.text for s in SCHOOLS)
def _has_degree(i): return any(d in i.text for d in DEGREES) or re.search(r"[ABM][A-Z\.]", i.text) is not None
def _match_gpa(i): return re.search(r"[0-4]\.\d{1,2}", i.text)


def _match_grade(i):
    g = _js_parse_float(i.text)
    return [_js_num_str(g)] if g == g and abs(g) != float("inf") and g <= 110 else None


SCHOOL = [(_has_school, 4), (_has_degree, -4), (has_number, -4)]
DEGREE = [(_has_degree, 4), (_has_school, -4), (has_number, -3)]
GPA = [(_match_gpa, 4, True), (_match_grade, 3, True), (has_comma, -3), (has_letter, -4)]


def extract_education(sections) -> list[dict]:
    out = []
    for sub in divide_into_subsections(section_lines(sections, ["education"])):
        items = [i for line in sub for i in line]
        idx = descriptions_line_idx(sub)
        out.append({"school": best_text(items, SCHOOL), "degree": best_text(items, DEGREE),
                    "gpa": best_text(items, GPA), "date": best_text(items, DATE_FEATURES),
                    "descriptions": bullet_points(sub[idx:]) if idx is not None else []})
    if out:
        courses = section_lines(sections, ["course"])
        if courses:
            out[0]["descriptions"].append("Courses: " + " ".join(i.text for line in courses for i in line))
    return out


# work experience
WORK_KEYWORDS = ["work", "experience", "employment", "history", "job"]
JOB_TITLES = ["Accountant", "Administrator", "Advisor", "Agent", "Analyst", "Apprentice", "Architect", "Assistant",
              "Associate", "Auditor", "Bartender", "Biologist", "Bookkeeper", "Buyer", "Carpenter", "Cashier", "CEO",
              "Clerk", "Co-op", "Co-Founder", "Consultant", "Coordinator", "CTO", "Developer", "Designer", "Director",
              "Driver", "Editor", "Electrician", "Engineer", "Extern", "Founder", "Freelancer", "Head", "Intern",
              "Janitor", "Journalist", "Laborer", "Lawyer", "Lead", "Manager", "Mechanic", "Member", "Nurse",
              "Officer", "Operator", "Operation", "Photographer", "President", "Producer", "Recruiter",
              "Representative", "Researcher", "Sales", "Server", "Scientist", "Specialist", "Supervisor", "Teacher",
              "Technician", "Trader", "Trainee", "Treasurer", "Tutor", "Vice", "VP", "Volunteer", "Webmaster", "Worker"]
TITLE = [(lambda i: any(w in JOB_TITLES for w in re.split(r"\s", i.text)), 4), (has_number, -4),
         (lambda i: len(re.split(r"\s", i.text)) > 5, -2)]


def extract_work(sections) -> list[dict]:
    out = []
    for sub in divide_into_subsections(section_lines(sections, WORK_KEYWORDS)):
        idx = descriptions_line_idx(sub)
        idx = 2 if idx is None else idx
        info = [i for line in sub[:idx] for i in line]
        date = best_text(info, DATE_FEATURES)
        title = best_text(info, TITLE)
        company = best_text(info, [(is_bold, 2), (get_has_text(date), -4), (get_has_text(title), -4)], False)
        out.append({"company": company, "title": title, "date": date, "descriptions": bullet_points(sub[idx:])})
    return out


def extract_projects(sections) -> list[dict]:
    out = []
    for sub in divide_into_subsections(section_lines(sections, ["project"])):
        idx = descriptions_line_idx(sub)
        idx = 1 if idx is None else idx
        info = [i for line in sub[:idx] for i in line]
        date = best_text(info, DATE_FEATURES)
        out.append({"project": best_text(info, [(is_bold, 2), (get_has_text(date), -4)], False), "date": date,
                    "descriptions": bullet_points(sub[idx:])})
    return out


def extract_skills(sections) -> dict:
    lines = section_lines(sections, ["skill"])
    idx = descriptions_line_idx(lines)
    idx = 0 if idx is None else idx
    featured = [i.text for line in lines[:idx] for i in line if i.text.strip()][:6] if idx else []
    return {"featured": featured, "descriptions": bullet_points(lines[idx:])}


# ------------------------------------------------------------------ the whole parse, plus what it saw
def parse(data: bytes) -> dict:
    """What OpenResume's parser extracts from a PDF, and the evidence: its section titles and the fonts it treats
    as bold."""
    items = read_pdf(data)
    lines = group_into_lines(items)
    sections = group_into_sections(lines)
    return {
        "profile": extract_profile(sections), "education": extract_education(sections),
        "work": extract_work(sections), "projects": extract_projects(sections), "skills": extract_skills(sections),
        "sections": [s for s in sections if s != PROFILE],
        "found": {"work": bool(section_lines(sections, WORK_KEYWORDS)), "education": bool(section_lines(sections, ["education"])),
                  "skills": bool(section_lines(sections, ["skill"])), "projects": bool(section_lines(sections, ["project"]))},
        "bold_fonts": sorted({i.font for i in items if is_bold(i)}),
        "fonts": sorted({i.font for i in items}),
        "lines": [[i.text for i in line] for line in lines],
    }
