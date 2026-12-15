"""Web UI: dashboard, queue, library, archive, history and settings.

One process runs the UI, the nightly scheduler and any job started from the UI.
Jobs run one at a time on a background thread and share the engine lock with the CLI.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import __version__, db
from ..daemon import Scheduler
from ..integrations import ApiError, Arr, Jellyfin
from ..profile import describe, list_profiles
from ..runner import STATUS, Busy, engine_lock, queue, run
from ..scan import refresh, scan
from ..settings import SECRET_KEYS, Settings, load, open_db, save
from ..swap import SwapError, days_left, delete_archived, restore
from .auth import COOKIE, MAX_AGE, check_password, make_session, read_session

log = logging.getLogger("dvdirect.web")
HERE = Path(__file__).parent
templates = Jinja2Templates(directory=str(HERE / "templates"))


def gb(n) -> str:
    n = n or 0
    return f"{n / 1024**4:.2f} TB" if n >= 1024**4 else f"{n / 1024**3:.1f} GB"


def ago(ts) -> str:
    if not ts:
        return ""
    s = int(time.time() - ts)
    if s < 90:
        return f"{s}s ago"
    if s < 5400:
        return f"{s // 60} min ago"
    if s < 172800:
        return f"{s // 3600} h ago"
    return f"{s // 86400} days ago"


def when(ts) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%a %d %b %H:%M") if ts else ""


def dur(a, b) -> str:
    if not a or not b:
        return ""
    s = int(b - a)
    return f"{s // 60} min {s % 60:02d} s" if s >= 60 else f"{s} s"


templates.env.filters.update(gb=gb, ago=ago, when=when, describe=describe,
                             base=os.path.basename, loads=lambda s: db.loads(s, []))
templates.env.globals.update(dur=dur, version=__version__)


class Worker:
    """Runs one engine job at a time on a background thread."""

    def __init__(self):
        self.thread: threading.Thread | None = None
        self.label = ""
        self.last_error = ""
        self.queue_run = False               # True while "Run the queue now" is going
        self.stop = threading.Event()        # "Stop after this film"

    @property
    def busy(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def submit(self, label: str, fn) -> bool:
        if self.busy:
            return False

        def wrap():
            con = open_db()
            try:
                fn(con, load(con))
                self.last_error = ""
            except Busy:
                self.last_error = "another job is running (nightly run or CLI)"
            except Exception as e:          # shown on the dashboard
                log.exception("job %s failed", label)
                self.last_error = f"{label}: {e}"
            finally:
                con.close()
                self.label = ""
                self.queue_run = False
        self.label = label
        self.stop.clear()
        if label != "Running the queue":
            self.queue_run = False
        self.thread = threading.Thread(target=wrap, name="dv-direct-job", daemon=True)
        self.thread.start()
        return True


def engine_busy(s: Settings) -> bool:
    """True if any process (this one, the nightly run or the CLI) holds the engine lock."""
    try:
        with engine_lock(s):
            return False
    except Busy:
        return True


def next_run(s: Settings) -> str:
    if not s.nightly_enabled:
        return "off"
    now = dt.datetime.now()
    h, m = map(int, s.window_start.split(":"))
    t = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if t <= now:
        t += dt.timedelta(days=1)
    return t.strftime("%a %H:%M")


def create_app(start_scheduler: bool = True) -> FastAPI:
    worker = Worker()
    sched_box: dict = {}

    @asynccontextmanager
    async def lifespan(app):
        con = open_db()
        s = load(con)
        if not s.session_secret:
            save(con, session_secret=secrets.token_hex(32))
        con.close()
        if start_scheduler:
            sch = Scheduler()
            sched_box["s"] = sch
            threading.Thread(target=sch.loop, name="dv-direct-scheduler", daemon=True).start()
        yield
        if "s" in sched_box:
            sched_box["s"].stop.set()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    app.state.worker = worker

    def ctx(request: Request, con, s: Settings, **kw) -> dict:
        return {"request": request, "s": s, "worker": worker, "status": dict(STATUS),
                "busy": worker.busy or engine_busy(s), **kw}

    def secret(s: Settings) -> str:
        return s.session_secret + s.admin_password_hash

    @app.middleware("http")
    async def auth(request: Request, call_next):
        p = request.url.path
        if p.startswith("/static/") or p in ("/login", "/health"):
            return await call_next(request)
        con = open_db()
        try:
            s = load(con)
        finally:
            con.close()
        if not s.admin_password_hash or not read_session(request.cookies.get(COOKIE), secret(s)):
            if request.headers.get("HX-Request"):
                return Response(status_code=401, headers={"HX-Redirect": "/login"})
            return RedirectResponse("/login", status_code=303)
        return await call_next(request)

    def page(request, name, **kw):
        con = open_db()
        try:
            s = load(con)
            return templates.TemplateResponse(request, name, ctx(request, con, s, con=con, **kw))
        finally:
            con.close()

    def back(request: Request, msg: str = "", default: str = "/"):
        url = request.headers.get("referer") or default
        r = RedirectResponse(url, status_code=303)
        if msg:
            r.set_cookie("dvd_flash", msg[:300], max_age=30, httponly=True, samesite="strict")
        return r

    @app.get("/health")
    def health():
        return PlainTextResponse("ok")

    # --- login ----------------------------------------------------------------
    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, error: str = ""):
        con = open_db()
        try:
            s = load(con)
        finally:
            con.close()
        return templates.TemplateResponse(request, "login.html",
                                          {"request": request, "s": s, "error": error,
                                           "no_password": not s.admin_password_hash})

    @app.post("/login")
    def login(request: Request, username: str = Form(""), password: str = Form("")):
        con = open_db()
        try:
            s = load(con)
        finally:
            con.close()
        if not s.admin_password_hash or username != s.admin_user or \
                not check_password(password, s.admin_password_hash):
            time.sleep(1)
            return RedirectResponse("/login?error=1", status_code=303)
        r = RedirectResponse("/", status_code=303)
        r.set_cookie(COOKIE, make_session(username, secret(s)), max_age=MAX_AGE, httponly=True,
                     samesite="strict")
        return r

    @app.post("/logout")
    def logout():
        r = RedirectResponse("/login", status_code=303)
        r.delete_cookie(COOKIE)
        return r

    # --- dashboard ------------------------------------------------------------
    def dashboard_data(con, s):
        q = queue(con)
        runs = [dict(r) for r in con.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1")]
        failed = con.execute("SELECT count(*) FROM files WHERE fail_size IS NOT NULL "
                             "AND fail_size = size AND fail_mtime = mtime").fetchone()[0]
        arch = con.execute("SELECT count(*), coalesce(sum(size),0) FROM swaps "
                           "WHERE state='done'").fetchone()
        done = con.execute("SELECT count(*), coalesce(sum(size),0) FROM swaps "
                           "WHERE state IN ('done','expired')").fetchone()
        return {"queue_n": len(q), "queue_size": sum(r["size"] for r in q),
                "last_run": runs[0] if runs else None, "failed": failed,
                "archive_n": arch[0], "archive_size": arch[1], "done_n": done[0],
                "next_run": next_run(s),
                "recent": [dict(r) for r in con.execute(
                    "SELECT * FROM jobs WHERE result != 'dry_run' ORDER BY id DESC LIMIT 8")]}

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        con = open_db()
        try:
            s = load(con)
            flash = request.cookies.get("dvd_flash", "")
            r = templates.TemplateResponse(request, "dashboard.html",
                                           ctx(request, con, s, flash=flash,
                                               **dashboard_data(con, s)))
            r.delete_cookie("dvd_flash")
            return r
        finally:
            con.close()

    @app.get("/partials/status", response_class=HTMLResponse)
    def status_partial(request: Request):
        con = open_db()
        try:
            s = load(con)
            watching = []
            jf = Jellyfin(s.jellyfin_url, s.jellyfin_key)
            if jf.configured:
                try:
                    watching = jf.now_playing()
                except ApiError:
                    watching = None
            return templates.TemplateResponse(request, "_status.html",
                                              ctx(request, con, s, watching=watching))
        finally:
            con.close()

    @app.post("/nightly")
    def toggle_nightly(request: Request, enabled: str = Form("")):
        con = open_db()
        try:
            save(con, nightly_enabled=enabled == "1")
        finally:
            con.close()
        return back(request, "Nightly run " + ("on" if enabled == "1" else "off"))

    @app.post("/run-now")
    def run_now(request: Request):
        def job(con, s):
            run(con, s, trigger="manual", ignore_window=True, stop_flag=worker.stop.is_set)
        if worker.busy:
            return back(request, "A job is already running")
        worker.queue_run = True              # before submit: the job clears it when done
        ok = worker.submit("Running the queue", job)
        return back(request, "Running the queue now. It stops if anyone starts watching."
                    if ok else "A job is already running")

    @app.post("/stop")
    def stop_run(request: Request):
        if worker.queue_run:
            worker.stop.set()
            return back(request, "Stopping after the film that is converting now")
        return back(request, "Nothing to stop")

    @app.post("/scan")
    def do_scan(request: Request):
        ok = worker.submit("Scanning the library", lambda con, s: _locked_scan(con, s))
        return back(request, "Scan started" if ok else "A job is already running")

    def _locked_scan(con, s):
        with engine_lock(s):
            STATUS.update(state="scanning", started=time.time())
            try:
                scan(con, s, progress=lambda st, p: STATUS.update(seen=st.seen, probed=st.probed))
            finally:
                STATUS.clear()
                STATUS["state"] = "idle"

    # --- queue ----------------------------------------------------------------
    @app.get("/queue", response_class=HTMLResponse)
    def queue_page(request: Request):
        con = open_db()
        try:
            s = load(con)
            q = queue(con)
            failed = [dict(r) for r in con.execute(
                "SELECT * FROM files WHERE action IN ('remux','convert_p7') AND fail_size IS NOT NULL "
                "AND fail_size = size AND fail_mtime = mtime ORDER BY path")]
            excluded = [dict(r) for r in con.execute(
                "SELECT * FROM files WHERE excluded=1 ORDER BY path")]
            flash = request.cookies.get("dvd_flash", "")
            r = templates.TemplateResponse(request, "queue.html", ctx(
                request, con, s, q=q, failed=failed, excluded=excluded, flash=flash,
                total=sum(x["size"] for x in q)))
            r.delete_cookie("dvd_flash")
            return r
        finally:
            con.close()

    @app.post("/queue/move")
    def move(request: Request, path: str = Form(...), to: str = Form(...)):
        con = open_db()
        try:
            paths = [r["path"] for r in queue(con)]
            if path in paths:
                i = paths.index(path)
                paths.pop(i)
                j = {"top": 0, "up": max(i - 1, 0), "down": min(i + 1, len(paths)),
                     "bottom": len(paths)}.get(to, i)
                paths.insert(j, path)
                for n, p in enumerate(paths):
                    con.execute("UPDATE files SET queue_pos=? WHERE path=?", ((n + 1) * 10, p))
        finally:
            con.close()
        return back(request)

    @app.post("/queue/exclude")
    def exclude(request: Request, path: str = Form(...), excluded: str = Form("1")):
        con = open_db()
        try:
            con.execute("UPDATE files SET excluded=? WHERE path=?", (int(excluded == "1"), path))
        finally:
            con.close()
        return back(request, ("Excluded " if excluded == "1" else "Back in the queue: ")
                    + os.path.basename(path))

    @app.post("/queue/retry")
    def retry(request: Request, path: str = Form(...)):
        con = open_db()
        try:
            con.execute("UPDATE files SET fail_size=NULL, fail_mtime=NULL, fail_reason=NULL, "
                        "excluded=0 WHERE path=?", (path,))
        finally:
            con.close()
        return back(request, "Back in the queue: " + os.path.basename(path))

    @app.post("/queue/convert")
    def convert_now(request: Request, path: str = Form(...)):
        def job(con, s):
            if not con.execute("SELECT 1 FROM files WHERE path=?", (path,)).fetchone():
                refresh(con, path, s)
            run(con, s, trigger="manual", only=[path], ignore_window=True, do_scan=False)
        ok = worker.submit("Converting " + os.path.basename(path), job)
        return back(request, ("Converting " + os.path.basename(path)) if ok
                    else "A job is already running")

    # --- library --------------------------------------------------------------
    @app.get("/library", response_class=HTMLResponse)
    def library(request: Request, q: str = "", action: str = "", page_n: int = 1):
        con = open_db()
        try:
            s = load(con)
            where, args = [], []
            if q:
                where.append("path LIKE ?")
                args.append(f"%{q}%")
            if action:
                where.append("action = ?")
                args.append(action)
            sql = "SELECT * FROM files" + (" WHERE " + " AND ".join(where) if where else "")
            total = con.execute(sql.replace("*", "count(*)", 1), args).fetchone()[0]
            per = 100
            rows = [dict(r) for r in con.execute(
                sql + " ORDER BY path LIMIT ? OFFSET ?", args + [per, (page_n - 1) * per])]
            counts = {r[0]: r[1] for r in con.execute(
                "SELECT action, count(*) FROM files GROUP BY action")}
            converted = {r["final"] for r in con.execute(
                "SELECT final FROM swaps WHERE state IN ('done','expired')")}
            return templates.TemplateResponse(request, "library.html", ctx(
                request, con, s, rows=rows, q=q, action=action, total=total, counts=counts,
                page_n=page_n, pages=max(1, (total + per - 1) // per), converted=converted))
        finally:
            con.close()

    # --- archive --------------------------------------------------------------
    @app.get("/archive", response_class=HTMLResponse)
    def archive(request: Request):
        con = open_db()
        try:
            s = load(con)
            rows = [dict(r) for r in con.execute(
                "SELECT * FROM swaps WHERE state IN ('done','restored','expired') "
                "ORDER BY id DESC LIMIT 300")]
            for r in rows:
                r["left"] = days_left(r["archive_day"], s) if r["state"] == "done" else None
            flash = request.cookies.get("dvd_flash", "")
            resp = templates.TemplateResponse(request, "archive.html", ctx(
                request, con, s, rows=rows, flash=flash,
                total=sum(r["size"] or 0 for r in rows if r["state"] == "done")))
            resp.delete_cookie("dvd_flash")
            return resp
        finally:
            con.close()

    @app.post("/archive/{sid}/restore")
    def do_restore(request: Request, sid: int):
        con = open_db()
        try:
            s = load(con)
            with engine_lock(s):
                restore(con, sid, s)
            msg = "Original restored and excluded from the queue"
        except Busy:
            msg = "A job is running; try again when it finishes"
        except SwapError as e:
            msg = f"Couldn't restore: {e}"
        finally:
            con.close()
        return back(request, msg)

    @app.post("/archive/{sid}/delete")
    def do_delete(request: Request, sid: int):
        con = open_db()
        try:
            s = load(con)
            with engine_lock(s):
                delete_archived(con, sid, s)
            msg = "Archived original deleted"
        except Busy:
            msg = "A job is running; try again when it finishes"
        except SwapError as e:
            msg = f"Couldn't delete: {e}"
        finally:
            con.close()
        return back(request, msg)

    # --- history --------------------------------------------------------------
    @app.get("/history", response_class=HTMLResponse)
    def history(request: Request):
        con = open_db()
        try:
            s = load(con)
            runs = [dict(r) for r in con.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 60")]
            jobs = [dict(r) for r in con.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 200")]
            return templates.TemplateResponse(request, "history.html",
                                              ctx(request, con, s, runs=runs, jobs=jobs))
        finally:
            con.close()

    @app.get("/jobs/{jid}/log", response_class=PlainTextResponse)
    def job_log(jid: int):
        con = open_db()
        try:
            r = con.execute("SELECT log_path FROM jobs WHERE id=?", (jid,)).fetchone()
        finally:
            con.close()
        if not r or not r["log_path"] or not os.path.isfile(r["log_path"]):
            return PlainTextResponse("no log for this job", status_code=404)
        return PlainTextResponse(Path(r["log_path"]).read_text(errors="replace"))

    # --- settings -------------------------------------------------------------
    EDITABLE = ["library_paths", "archive_path", "retention_days", "window_start", "window_stop",
                "cleanup_time", "subtitle_languages", "audio_transcode", "profile",
                "jellyfin_url", "jellyfin_key", "radarr_url", "radarr_key", "sonarr_url",
                "sonarr_key", "notify_url", "notify_on", "min_free_gb_nas", "require_jellyfin"]

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        con = open_db()
        try:
            s = load(con)
            flash = request.cookies.get("dvd_flash", "")
            r = templates.TemplateResponse(request, "settings.html", ctx(
                request, con, s, flash=flash, profiles=list_profiles(), secrets=SECRET_KEYS))
            r.delete_cookie("dvd_flash")
            return r
        finally:
            con.close()

    @app.post("/settings")
    async def settings_save(request: Request):
        form = await request.form()
        changes = {}
        for k in EDITABLE:
            if k == "require_jellyfin":
                changes[k] = form.get(k) == "1"
                continue
            if k not in form:
                continue
            v = str(form[k]).strip()
            if k in SECRET_KEYS and not v:
                continue                    # empty secret field = keep the stored one
            changes[k] = v
        con = open_db()
        try:
            for k in ("window_start", "window_stop", "cleanup_time"):
                h, _, m = changes.get(k, "00:00").partition(":")
                if not (h.isdigit() and m.isdigit() and int(h) < 24 and int(m) < 60):
                    return back(request, f"{k}: use HH:MM")
            save(con, **changes)
            msg = "Settings saved"
        except (ValueError, KeyError) as e:
            msg = f"Not saved: {e}"
        finally:
            con.close()
        return back(request, msg, "/settings")

    @app.post("/settings/test/{svc}", response_class=HTMLResponse)
    def settings_test(svc: str):
        con = open_db()
        try:
            s = load(con)
        finally:
            con.close()
        client = {"jellyfin": Jellyfin(s.jellyfin_url, s.jellyfin_key),
                  "radarr": Arr(s.radarr_url, s.radarr_key, "movie"),
                  "sonarr": Arr(s.sonarr_url, s.sonarr_key, "series")}.get(svc)
        if client is None:
            return HTMLResponse("unknown service", status_code=404)
        if not client.configured:
            return HTMLResponse('<span class="muted">not configured (save first)</span>')
        try:
            return HTMLResponse(f'<span class="ok">OK: {client.test()}</span>')
        except ApiError as e:
            return HTMLResponse(f'<span class="bad">{e}</span>')

    return app


def serve(host: str = "0.0.0.0", port: int = 8095):
    import uvicorn
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
    uvicorn.run(create_app(), host=host, port=port, log_level="warning", proxy_headers=True)
