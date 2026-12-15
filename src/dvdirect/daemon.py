"""The long-running service: nightly run and daily archive cleanup.

The web UI (when installed) runs this scheduler in a background thread. Without
it, `dv-direct serve` runs the scheduler alone.
"""
from __future__ import annotations

import datetime as dt
import logging
import shutil
import signal
import threading

from . import db, notify
from .runner import Busy, _hm, engine_lock, in_window, run
from .settings import load, open_db
from .swap import cleanup, recover

log = logging.getLogger("dvdirect.daemon")


def _get(con, key):
    r = con.execute("SELECT value FROM settings WHERE key=?", ("_state." + key,)).fetchone()
    return db.loads(r["value"]) if r else None


def _put(con, key, value):
    con.execute("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE "
                "SET value=excluded.value", ("_state." + key, db.dumps(value)))


def night_of(now: dt.datetime, start: str) -> str:
    """The date the current night window started on (a window can cross midnight)."""
    t = _hm(start)
    d = now.date() if now.time() >= t else now.date() - dt.timedelta(days=1)
    return d.isoformat()


class Scheduler:
    def __init__(self, clock=dt.datetime.now):
        self.clock = clock
        self.stop = threading.Event()
        self.running = threading.Event()      # a run is in progress
        self.con = open_db()

    def startup(self):
        s = load(self.con)
        try:
            with engine_lock(s):
                n = recover(self.con)
                if n:
                    log.warning("rolled back %d interrupted swap(s)", n)
                if s.work.exists():
                    for p in s.work.glob("job-*"):
                        shutil.rmtree(p, ignore_errors=True)
        except Busy:
            log.info("engine busy at startup (a CLI job?); skipping recovery")

    def tick(self):
        s = load(self.con)
        now = self.clock()
        if s.nightly_enabled and in_window(now, s.window_start, s.window_stop):
            night = night_of(now, s.window_start)
            if _get(self.con, "last_night") != night:
                _put(self.con, "last_night", night)
                self.running.set()
                try:
                    sm = run(self.con, s, trigger="schedule", clock=self.clock,
                             stop_flag=self.stop.is_set)
                    log.info("nightly run: %s", sm.line())
                    notify.after_run(s, sm)
                except Busy:
                    log.warning("nightly run skipped: another job is running")
                except Exception as e:      # keep the service alive; report it
                    log.exception("nightly run crashed")
                    notify.send(s, "dv-direct: nightly run crashed", str(e))
                finally:
                    self.running.clear()
        today = now.date().isoformat()
        if now.time() >= _hm(s.cleanup_time) and _get(self.con, "last_cleanup") != today:
            _put(self.con, "last_cleanup", today)
            try:
                with engine_lock(s):
                    cleanup(self.con, s, say=log.info)
            except Busy:
                _put(self.con, "last_cleanup", None)      # try again next tick

    def loop(self, interval: float = 30):
        self.startup()
        log.info("scheduler started")
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("scheduler tick failed")
            self.stop.wait(interval)
        log.info("scheduler stopped")


def serve_scheduler_only():
    sch = Scheduler()

    def _stop(*_):
        sch.stop.set()
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    sch.loop()
