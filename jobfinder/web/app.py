import asyncio
import hashlib
import io
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlparse

import pandas as pd
from fastapi import BackgroundTasks, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .. import (answers, ats, health, matching, openresume, packs, paycalc, resume_check, salary, settings,
               similarity, sinks, skills, store)
from ..analysis import analyze
from . import api, auth, filters, scheduler, security, worker_api

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
OPEN_PATHS = {"/login", "/api/login", "/healthz", "/robots.txt", "/manifest.webmanifest", "/icon.svg"}
logging.basicConfig(level=logging.INFO)


templates.env.filters["safe_url"] = filters.safe_url
templates.env.filters["plain"] = filters.plain
templates.env.policies["json.dumps_kwargs"] = {"sort_keys": True, "ensure_ascii": False}  # tojson still escapes <>&'
templates.env.filters["money"] = filters.money
templates.env.filters["pay"] = filters.pay
templates.env.filters["inr"] = paycalc.inr
templates.env.filters["apply_link"] = filters.apply_link
templates.env.filters["careers_search"] = filters.careers_search
templates.env.filters["applicants"] = filters.applicants
templates.env.filters["date"] = lambda v: v.strftime("%d %b") if pd.notna(v) else ""


@asynccontextmanager
async def lifespan(app):
    if not settings.PASSWORD_HASH:
        settings.password()  # generate + print credentials on first run
    con = store.connect()
    store.backfill(con)
    # Nothing can be scanning while we start, so an unfinished scan was cut off by a restart. Drop it,
    # or it would count as still running and hold off the next scheduled scan for hours.
    cut = con.execute("DELETE FROM scans WHERE finished IS NULL").rowcount
    con.commit()
    if cut:
        logging.getLogger("jobfinder").info("dropped %d scan(s) interrupted by a restart", cut)
    removed = store.merge_duplicates(con)
    if removed:
        logging.getLogger("jobfinder").info("merged %d duplicate jobs", removed)
    con.close()
    tasks = [asyncio.create_task(scheduler.loop()), asyncio.create_task(scheduler.reminder_loop()),
             asyncio.create_task(scheduler.refetch_loop()), asyncio.create_task(asyncio.to_thread(_score_resume))]
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(api.router)
app.include_router(worker_api.router)


@app.middleware("http")
async def require_login(request: Request, call_next):
    # /api/worker/* checks its own bearer token
    if request.url.path in OPEN_PATHS or request.url.path.startswith("/api/worker/") or request.session.get("user"):
        return await call_next(request)
    if request.method == "GET" and "application/json" not in request.headers.get("accept", ""):
        return RedirectResponse("/login", 303)
    return JSONResponse({"error": "login required"}, status_code=401)


app.middleware("http")(security.harden)  # outside require_login, so floods are cut before any work


# added last = outermost, so the session is available to the middleware above
app.add_middleware(SessionMiddleware, secret_key=settings.SECRET_KEY, https_only=settings.SECURE_COOKIES,
                   same_site="lax", max_age=60 * 60 * 24 * 14, session_cookie="jf_session")
if settings.PUBLIC_URL:  # refuse forged Host headers once the real hostname is known
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[urlparse(settings.PUBLIC_URL).hostname,
                                                             "localhost", "127.0.0.1", "[::1]"])
app.add_middleware(security.BodyLimit)


def render(request: Request, name: str, **ctx):
    con = store.connect()
    try:
        ctx["counts"] = store.counts(con)
    finally:
        con.close()
    ctx["path"] = request.url.path
    return templates.TemplateResponse(request, name, ctx)


def back(request: Request, default="/"):
    ref = urlparse(request.headers.get("referer", ""))
    if not ref.path.startswith("/") or ref.path.startswith("//"):  # local paths only
        return RedirectResponse(default, 303)
    return RedirectResponse(ref.path + ("?" + ref.query if ref.query else ""), 303)


# ------------------------------------------------------------------ auth
@app.get("/robots.txt")
def robots():
    return Response("User-agent: *\nDisallow: /\n", media_type="text/plain")


@app.get("/manifest.webmanifest")
def manifest():
    return JSONResponse({"name": "Sift", "short_name": "Sift", "start_url": "/", "display": "standalone",
                         "background_color": "#f3f1ec", "theme_color": "#f3f1ec",
                         "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}]},
                        media_type="application/manifest+json")


ICON = (HERE / "logo.svg").read_text()


@app.get("/icon.svg")
def icon():
    return Response(ICON, media_type="image/svg+xml")


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return templates.TemplateResponse(request, "login.html", {"error": None, "path": "/login"})


@app.post("/login")
def login(request: Request, username: str = Form(""), password: str = Form("")):
    ip = security.client_ip(request)
    if auth.locked(ip):
        return templates.TemplateResponse(request, "login.html",
                                          {"error": "Too many attempts. Try again in 10 minutes.", "path": "/login"}, 429)
    if auth.check(username, password, ip):
        request.session.clear()
        request.session["user"] = username
        return RedirectResponse("/", 303)
    return templates.TemplateResponse(request, "login.html", {"error": "Wrong username or password.", "path": "/login"}, 401)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", 303)


# ------------------------------------------------------------------ swipe
SWIPE_BATCH = 15


@app.get("/", response_class=HTMLResponse)
def swipe_page(request: Request):
    con = store.connect()
    try:
        # the first cards come with the page; the page fetches more from /api/queue and sends swipes in the background
        left, jobs = api.batch(con, SWIPE_BATCH, [])
        return render(request, "swipe.html", jobs=jobs, left=left, has_profile=bool(store.load_profile(con)[1]),
                      configured=scheduler.configured(con),
                      can_undo=bool(con.execute("SELECT 1 FROM jobs WHERE swiped_at IS NOT NULL LIMIT 1").fetchone()))
    finally:
        con.close()


@app.post("/swipe")
def swipe(bg: BackgroundTasks, url: str = Form(...), action: str = Form(...)):
    status = {"save": "saved", "research": "research", "pass": "rejected"}.get(action)
    if not status:
        return Response(status_code=400)
    con = store.connect()
    try:
        store.set_status(con, url, status, swipe=True)
        if status == "saved":
            bg.add_task(sinks.notify, "saved", store.get_job(con, url))
    finally:
        con.close()
    return RedirectResponse("/", 303)


@app.post("/block")
def block_company(request: Request, company: str = Form(...)):
    """Block a job's company: its jobs leave the swipe queue and the to-apply, research and passed lists.
    Nothing is deleted; unblock on the Profile page and they come back."""
    con = store.connect()
    try:
        store.set_blocked_companies(con, store.blocked_companies(con) + [company])
    finally:
        con.close()
    return back(request, "/")


@app.post("/block-title")
def block_title(request: Request, term: str = Form(...)):
    """Hide every job whose title names this word or skill (".NET", "Java"). Unhide on the Profile page."""
    con = store.connect()
    try:
        store.set_blocked_terms(con, store.blocked_terms(con) + [term])
    finally:
        con.close()
    return back(request, "/")


@app.post("/undo")
def undo():
    con = store.connect()
    try:
        store.undo_last_swipe(con)
    finally:
        con.close()
    return RedirectResponse("/", 303)


# ------------------------------------------------------------------ saved list
LISTS = ("saved", "research", "applied", "interviewing", "offer", "closed", "rejected")


def _list(status: str) -> pd.DataFrame:
    con = store.connect()
    try:
        prof = matching.Profile(con)
        df = store.load(con, status, description=False)
        if status not in store.PIPELINE:  # applications you sent stay visible whatever you block later
            df = matching.hide(df, prof)
        df = skills.add_match(df, prof.skills, prof.years)
        if status not in store.PIPELINE:
            df = matching.enrich(df, prof)
    finally:
        con.close()
    if status in store.PIPELINE:  # where you stand with each application: latest news first
        return df.sort_values("stage_at", ascending=False, na_position="last")
    return matching.order(df)


def _days_ago(ts) -> int | None:
    try:
        return (pd.Timestamp.now("UTC") - pd.Timestamp(ts)).days
    except (TypeError, ValueError):
        return None


@app.get("/saved", response_class=HTMLResponse)
def saved(request: Request, status: str = "saved"):
    if status not in LISTS:
        status = "saved"
    con = store.connect()
    try:
        due = set(store.follow_ups(con))
        history = store.applied_companies(con)
        chips = answers.chips(answers.load(con))
    finally:
        con.close()
    df = _list(status)
    jobs = df.astype(object).where(df.notna(), None).to_dict("records")  # NaN would read as true in templates
    for j in jobs:
        j["follow_up"] = j["job_url"] in due
        j["applied_days"] = _days_ago(j.get("applied_at"))
        j["stage_days"] = _days_ago(j.get("stage_at"))
        j["company_note"] = None if status in store.PIPELINE else store.company_note(history, j["company"])
    if status == "applied":  # the ones to chase first
        jobs.sort(key=lambda j: not j["follow_up"])
    return render(request, "saved.html", jobs=jobs, status=status, due=len(due), chips=chips)


@app.get("/saved.csv")
def saved_csv(status: str = "saved"):
    df = _list(status if status in LISTS else "saved")
    out = df.assign(skills=df["skills"].map(", ".join), missing=df["missing"].map(", ".join),
                    salary=[filters.pay(r) for r in df.to_dict("records")])[
        ["title", "company", "search_city", "match_%", "salary", "exp_min", "exp_max", "date_posted", "skills", "missing",
         "applicants", "apply_mode", "applied_at", "stage_at", "job_url", "apply_url"]]
    return Response(out.to_csv(index=False), media_type="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={status}-jobs.csv"})


@app.post("/job/status")
def job_status(request: Request, bg: BackgroundTasks, url: str = Form(...), status: str = Form(...)):
    if status not in store.STATUSES:
        return Response(status_code=400)
    con = store.connect()
    try:
        store.set_status(con, url, status)
        bg.add_task(sinks.notify, "status", store.get_job(con, url))
    finally:
        con.close()
    return back(request, "/saved")


@app.post("/job/followed")
def job_followed(request: Request, url: str = Form(...)):
    """You chased this application: quiet for another week."""
    con = store.connect()
    try:
        store.followed_up(con, url)
    finally:
        con.close()
    return back(request, "/saved?status=applied")


# ------------------------------------------------------------------ analysis
@app.get("/analysis", response_class=HTMLResponse)
def analysis_page(request: Request):
    con = store.connect()
    try:
        prof = matching.Profile(con)
        df = store.load(con, description=False)
    finally:
        con.close()
    return render(request, "analysis.html", a=analyze(df, prof.skills, prof.years), has_profile=bool(prof.skills))


# ------------------------------------------------------------------ profile
@app.get("/profile", response_class=HTMLResponse)
def profile_page(request: Request, msg: str = ""):
    con = store.connect()
    try:
        prof = matching.Profile(con)
    finally:
        con.close()
    return render(request, "profile.html", prof=prof, all_skills=list(skills.SKILLS), msg=msg)


async def _ingest_resume(file: UploadFile) -> tuple[list[str] | None, str]:
    """Validate and store an uploaded resume: profile text, skills, and the ATS-check report."""
    data = await file.read(5 * 1024 * 1024 + 1)
    if len(data) > 5 * 1024 * 1024 or not data.startswith(b"%PDF"):
        return None, "Upload a PDF under 5MB"
    try:
        text = skills.pdf_text(io.BytesIO(data))
        try:  # the real OpenResume parser, ported; Sift's own rough rules stand in if it fails on an odd PDF
            ors = openresume.parse(data)
        except Exception:
            logging.getLogger("jobfinder").exception("OpenResume parse failed")
            ors = None
        report = resume_check.analyse(resume_check.read_pdf(data), ors)
    except Exception:
        return None, "Could not read that PDF"
    try:  # how other kinds of hiring software read it; a bonus, never a reason to refuse the upload
        rd = ats.compare(ats.read(data), report["parsed"].get("name"))
        report["readers"] = {**rd, "advice": ats.advice(rd["lost"])}
    except Exception:
        logging.getLogger("jobfinder").exception("resume readers check failed")
    found = sorted(skills.extract(text))
    con = store.connect()
    try:
        store.save_profile(con, text, found)
        store.set_kv(con, "years", None)
        store.set_kv(con, "resume_report", report)
    finally:
        con.close()
    return found, ""


def _score_resume() -> None:
    """Resume similarity for every job (all of them after a new resume, else only new ones)."""
    con = store.connect()
    try:
        similarity.refresh(con)
    except Exception:
        logging.getLogger("jobfinder").exception("resume similarity failed")
    finally:
        con.close()


@app.post("/profile/resume")
async def upload_resume(bg: BackgroundTasks, file: UploadFile = File(...)):
    found, err = await _ingest_resume(file)
    if not err:
        bg.add_task(_score_resume)
    return RedirectResponse(f"/profile?msg={quote(err or f'Parsed {len(found)} skills')}", 303)


# ------------------------------------------------------------------ resume check
def resume_view() -> dict | None:
    con = store.connect()
    try:
        rep = store.get_kv(con, "resume_report")
        if not rep:
            return None
        prof = matching.Profile(con)
        mkt = resume_check.market(store.load(con, description=False), set(prof.skills), prof.years)
        scr = _screen(con, prof)
    finally:
        con.close()
    return {**rep, "market": mkt, "screen": scr, "score": resume_check.overall(rep["notes"], mkt)}


def _screen(con, prof) -> dict | None:
    """The keyword-screen run over scanned postings; cached until the resume or the job set changes."""
    if not prof.resume_text:
        return None
    n, newest = con.execute("SELECT COUNT(*), MAX(first_seen) FROM jobs").fetchone()
    key = f"{hashlib.sha1(prof.resume_text.encode()).hexdigest()}|{prof.years}|{n}|{newest}"
    cached = store.get_kv(con, "ats_screen")
    if cached and cached.get("key") == key:
        return cached["result"]
    df = store.load(con).sort_values("first_seen", ascending=False)
    result = ats.screen(prof.resume_text, df, prof.years)
    if result:
        result.pop("per_job")
    store.set_kv(con, "ats_screen", {"key": key, "result": result})
    return result


@app.get("/resume", response_class=HTMLResponse)
def resume_page(request: Request, msg: str = ""):
    return render(request, "resume.html", r=resume_view(), msg=msg)


@app.post("/resume/upload")
async def resume_upload(bg: BackgroundTasks, file: UploadFile = File(...)):
    found, err = await _ingest_resume(file)
    if not err:
        bg.add_task(_score_resume)
    return RedirectResponse(f"/resume?msg={quote(err)}" if err else "/resume", 303)


@app.post("/profile/skills")
async def save_skills(request: Request):
    form = await request.form()
    chosen = [s for s in form.getlist("skills") if s in skills.SKILLS]
    years = str(form.get("years", "")).strip()
    con = store.connect()
    try:
        store.save_profile(con, store.load_profile(con)[0], chosen)
        store.set_kv(con, "years", float(years) if years.replace(".", "", 1).isdigit() else None)
    finally:
        con.close()
    return RedirectResponse("/profile?msg=Saved", 303)


@app.post("/profile/blocked")
def save_blocked(companies: str = Form("")):
    """One company per line; their jobs are hidden from the swipe queue and the digest."""
    con = store.connect()
    try:
        n = len(store.set_blocked_companies(con, companies.splitlines()[:500]))
    finally:
        con.close()
    return RedirectResponse(f"/profile?msg={quote(f'Blocking {n} companies' if n else 'No companies blocked')}", 303)


@app.post("/profile/blocked-titles")
def save_blocked_titles(terms: str = Form("")):
    """One word or skill per line; jobs whose title names one are hidden like a blocked company's."""
    con = store.connect()
    try:
        n = len(store.set_blocked_terms(con, terms.splitlines()[:200]))
    finally:
        con.close()
    return RedirectResponse(f"/profile?msg={quote(f'Hiding titles with {n} words' if n else 'No title words hidden')}", 303)


# ------------------------------------------------------------------ answer bank and salary calculator
def _rupees(text) -> float | None:
    """'6.5 LPA', '6.5', '₹6,50,000' or '650000' -> rupees a year (small numbers are taken as lakhs)."""
    return salary.parse_amount(text)


@app.get("/answers", response_class=HTMLResponse)
def answers_page(request: Request, msg: str = ""):
    q = request.query_params
    con = store.connect()
    try:
        data = answers.load(con)
        prof = matching.Profile(con)
        mkt = paycalc.market(store.load(con, description=False), prof.years)
    finally:
        con.close()
    a = paycalc.Assumptions.from_form(q)
    ctc = _rupees(q.get("ctc")) if q.get("ctc") else _rupees(data.get("current_ctc"))
    monthly = _rupees(q.get("monthly")) if q.get("monthly") else None
    calc = paycalc.breakdown(ctc, a) if ctc else None
    back_calc = None
    if monthly:
        need = paycalc.ctc_for_monthly(monthly, a)
        back_calc = {"monthly": monthly, "ctc": need, "lpa": paycalc.lpa(need)}
    days = re.search(r"\d+", data.get("notice", "")) if data.get("notice") else None
    notice_days = 0 if re.search(r"immediate|fresher", data.get("notice", ""), re.I) else (int(days.group(0)) if days else None)
    join = (datetime.now() + timedelta(days=notice_days)).strftime("%d %b %Y") if notice_days is not None else None
    current = _rupees(data.get("current_ctc"))
    return render(request, "answers.html", fields=answers.FIELDS, terms=answers.TERMS, data=data, msg=msg,
                  calc=calc, a=a, ctc_lpa=(ctc / paycalc.LAKH if ctc else None), back_calc=back_calc, mkt=mkt,
                  lpa=paycalc.lpa, current=current, notice_days=notice_days, join=join,
                  years=prof.years, india=packs.active().region.salary.get("currency") == "INR")


@app.post("/answers")
async def answers_save(request: Request):
    form = await request.form()
    con = store.connect()
    try:
        answers.save(con, form)
    finally:
        con.close()
    return RedirectResponse("/answers?msg=Saved", 303)


# ------------------------------------------------------------------ scanning
@app.get("/scan", response_class=HTMLResponse)
def scan_page(request: Request, msg: str = ""):
    con = store.connect()
    try:
        cfg = scheduler.get_config(con)
        return render(request, "scan.html", cfg=cfg, scans=store.recent_scans(con), state=scheduler.state, msg=msg,
                      alerts=health.alerts(con),
                      configured=scheduler.configured(con),
                      discord=bool(settings.DISCORD_WEBHOOK_URL), reminder_times=settings.REMINDER_TIMES,
                      reminder_tz=scheduler.reminder_tz(), worker_enabled=bool(settings.WORKER_TOKEN),
                      worker_seen=store.get_kv(con, "worker_seen"), laptop=scheduler.laptop_mode(cfg),
                      all_queries=sorted(set(packs.active().field.queries) | set(cfg["queries"])),
                      CITIES=list(packs.active().region.cities), SITES=packs.active().region.sites)
    finally:
        con.close()


@app.post("/scan/test-alert")
def test_alert():
    from ..sinks.discord import DiscordSink
    try:
        DiscordSink().test()
        msg = "Test message sent"
    except Exception as e:
        msg = f"Alert test failed: {e}"
    return RedirectResponse(f"/scan?msg={quote(msg)}", 303)


@app.get("/scan/status")
def scan_status():
    return scheduler.state


@app.post("/scan/run")
async def scan_run():
    con = store.connect()
    try:
        laptop = scheduler.laptop_mode(scheduler.get_config(con))
        if laptop:  # the laptop picks this up the next time it checks in (within a minute)
            store.set_kv(con, "scan_requested", store.now())
    finally:
        con.close()
    if laptop:
        return RedirectResponse("/scan?msg=Asked%20the%20laptop%20to%20scan.%20It%20starts%20within%20a%20minute%20if%20it%20is%20on.", 303)
    if scheduler.state["running"]:
        return RedirectResponse(f"/scan?msg={quote('A scan is already running. Stop it first to start a fresh one.')}", 303)
    asyncio.get_running_loop().run_in_executor(None, lambda: scheduler.run_now(manual=True))
    return RedirectResponse("/scan", 303)


@app.post("/scan/stop")
def scan_stop():
    con = store.connect()
    try:
        msg = scheduler.request_stop(con)
    finally:
        con.close()
    return RedirectResponse(f"/scan?msg={quote(msg)}", 303)


@app.post("/scan/alert/dismiss")
def alert_dismiss(key: str = Form(...)):
    con = store.connect()
    try:
        health.dismiss(con, key)
    finally:
        con.close()
    return RedirectResponse("/scan", 303)


@app.post("/scan/config")
async def scan_config(request: Request):
    f = await request.form()
    extra = [q.strip()[:80] for q in str(f.get("extra", "")).splitlines() if q.strip()]

    def num(key, default, lo, hi):
        try:
            return min(hi, max(lo, float(f.get(key) or default)))
        except ValueError:
            return default

    cfg = {
        "enabled": f.get("enabled") == "on",
        "interval_hours": num("interval_hours", 2, 0.25, 168),
        "scan_times": scheduler.parse_times(f.get("scan_times")),
        "queries": list(dict.fromkeys(q[:80] for q in f.getlist("queries") + extra))[:20],
        "cities": [c for c in f.getlist("cities") if c in packs.active().region.cities],
        "sites": [s for s in f.getlist("sites") if s in packs.active().region.sites],
        "results": int(num("results", 30, 5, 100)),
        "days": int(num("days", 7, 1, 30)),
        "full_descriptions": f.get("full_descriptions") == "on",
        "pause_seconds": num("pause_seconds", 60, 0, 600),
        "retries": int(num("retries", 3, 0, 10)),
        "retry_wait_minutes": num("retry_wait_minutes", 30, 1, 240),
        "scanner": "laptop" if f.get("scanner") == "laptop" else "server",
        "laptop_pause_seconds": num("laptop_pause_seconds", 10, 0, 600),
        "laptop_retry_wait_minutes": num("laptop_retry_wait_minutes", 10, 1, 240),
        "laptop_linkedin_descriptions": f.get("laptop_linkedin_descriptions") == "on",
    }
    con = store.connect()
    try:
        store.set_kv(con, "scan_config", cfg)
    finally:
        con.close()
    return RedirectResponse("/scan", 303)
