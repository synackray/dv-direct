import os
import time

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from dvdirect.settings import save  # noqa: E402
from dvdirect.web.app import create_app  # noqa: E402
from dvdirect.web.auth import hash_password, make_session, read_session  # noqa: E402


@pytest.fixture
def web(env):
    save(env.con, admin_password_hash=hash_password("correct horse"), session_secret="x" * 32)
    app = create_app(start_scheduler=False)
    with TestClient(app) as c:
        yield c, app


def login(c):
    r = c.post("/login", data={"username": "admin", "password": "correct horse"},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"


def wait(app):
    for _ in range(600):
        if not app.state.worker.busy:
            return
        time.sleep(0.1)
    raise AssertionError("job didn't finish")


def test_auth(web):
    c, _ = web
    assert c.get("/", follow_redirects=False).headers["location"] == "/login"
    assert c.post("/login", data={"username": "admin", "password": "nope"},
                  follow_redirects=False).headers["location"] == "/login?error=1"
    login(c)
    assert c.get("/").status_code == 200
    assert c.get("/static/htmx.min.js").status_code == 200
    v = make_session("admin", "s")
    assert read_session(v, "s") == "admin" and read_session(v, "other") is None
    assert read_session(v.replace("admin", "evil"), "s") is None


def test_no_password_shows_how_to_set_one(env):
    app = create_app(start_scheduler=False)
    with TestClient(app) as c:
        assert "dv-direct password" in c.get("/login").text
        assert c.get("/queue", follow_redirects=False).status_code == 303


def test_pages_and_convert_restore(web, env, samples):
    c, app = web
    login(c)
    src = env.add("p8.mkv", samples)
    c.post("/scan")
    wait(app)
    for url in ("/", "/queue", "/library", "/library?action=remux&q=Film", "/archive",
                "/history", "/settings", "/partials/status"):
        r = c.get(url)
        assert r.status_code == 200, url
    assert "Film (2020).mkv" in c.get("/queue").text
    c.post("/queue/convert", data={"path": src})
    wait(app)
    assert app.state.worker.last_error == ""
    assert os.path.isfile(src[:-4] + ".mp4")
    assert "converted" in c.get("/history").text
    assert "day(s) left" in c.get("/archive").text
    c.post("/archive/1/restore")
    assert os.path.isfile(src) and not os.path.exists(src[:-4] + ".mp4")
    assert "Include again" in c.get("/queue").text


def test_settings_save_and_test(web, env):
    c, _ = web
    login(c)
    r = c.post("/settings", data={"window_start": "01:30", "window_stop": "05:00",
                                  "cleanup_time": "05:30", "retention_days": "14",
                                  "subtitle_languages": "eng,ita", "jellyfin_key": "",
                                  "library_paths": "/a\n/b", "require_jellyfin": "1"},
               follow_redirects=False)
    assert r.status_code == 303
    from dvdirect.settings import load
    s = load(env.con)
    assert (s.window_start, s.retention_days, s.library_paths) == ("01:30", 14, ["/a", "/b"])
    assert s.jellyfin_key == "k"                       # empty secret field keeps the old one
    c.post("/settings", data={"window_start": "25:00"})
    assert load(env.con).window_start == "01:30"       # rejected
    assert "OK: Jellyfin" in c.post("/settings/test/jellyfin").text


def test_queue_order(web, env, samples):
    c, app = web
    login(c)
    for n in ("p5.mkv", "p7.mkv", "p8.mkv"):
        env.add(n, samples, title=n[:2], name=n)
    c.post("/scan")
    wait(app)
    from dvdirect.runner import queue
    names = lambda: [os.path.basename(r["path"]) for r in queue(env.con)]
    assert names() == ["p5.mkv", "p7.mkv", "p8.mkv"]
    p8 = [r["path"] for r in queue(env.con)][2]
    c.post("/queue/move", data={"path": p8, "to": "top"})
    assert names() == ["p8.mkv", "p5.mkv", "p7.mkv"]
    c.post("/queue/exclude", data={"path": p8})
    assert names() == ["p5.mkv", "p7.mkv"]


def test_theme_cookie(web):
    c, _ = web
    login(c)
    assert "data-theme" not in c.get("/").text.split("<head>")[0]          # system by default
    c.cookies.set("dvd_theme", "dark")
    assert '<html lang="en" data-theme="dark">' in c.get("/").text
    c.cookies.set("dvd_theme", "evil\"><script>")
    assert "evil" not in c.get("/").text                                     # only light/dark


def test_run_queue_now_and_stop(web, env, samples):
    c, app = web
    login(c)
    for n in ("p5.mkv", "p8.mkv"):
        env.add(n, samples, title=n[:2], name=n)
    w = app.state.worker
    # Ask it to stop straight away: the run ends before the first film.
    c.post("/run-now")
    w.stop.set()
    wait(app)
    from dvdirect.runner import queue
    assert len(queue(env.con)) in (1, 2)
    c.post("/run-now")
    wait(app)
    assert queue(env.con) == []
    r = env.con.execute("SELECT trigger, stop_reason FROM runs ORDER BY id").fetchall()
    assert r[0]["trigger"] == "manual" and "stopped by request" in (r[0]["stop_reason"] or "")
