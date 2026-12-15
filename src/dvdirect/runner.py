"""The nightly run and single-file jobs, with all the guards.

Guards: one job at a time (file lock shared by the service and the CLI), night
window (no new file after window_stop), stop for the night if anyone is watching,
failed files not retried until they change, free space checked on both disks.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import logging
import os
import shutil
import time
from contextlib import contextmanager
from dataclasses import dataclass, field

from . import db
from .convert import ConvertError, Skip, build, free_bytes, make_plan, space_needed, verify
from .integrations import ApiError, Jellyfin
from .scan import refresh, scan
from .settings import Settings
from .swap import Deferred, SwapError, check_not_playing, recover, swap

log = logging.getLogger("dvdirect.runner")

CONVERTED, SKIPPED, DEFERRED, FAILED, DRY_RUN = "converted", "skipped", "deferred", "failed", "dry_run"


class Busy(Exception):
    pass


# What this process is doing right now, for the web UI. Only the process running the
# job updates it; the UI also checks the engine lock to see jobs started from the CLI.
STATUS: dict = {"state": "idle"}


def _status(**kw):
    STATUS.clear()
    STATUS.update(state="idle")
    STATUS.update(kw)


@contextmanager
def engine_lock(s: Settings):
    s.data_dir.mkdir(parents=True, exist_ok=True)
    f = open(s.data_dir / "engine.lock", "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        raise Busy("another job is running")
    try:
        yield
    finally:
        fcntl.flock(f, fcntl.LOCK_UN)
        f.close()


def _hm(s: str) -> dt.time:
    h, m = s.split(":")
    return dt.time(int(h), int(m))


def in_window(now: dt.datetime, start: str, stop: str) -> bool:
    """True if a new file may start now. Handles windows that cross midnight."""
    a, b, t = _hm(start), _hm(stop), now.time()
    return a <= t < b if a <= b else (t >= a or t < b)


def queue(con, only: list[str] | None = None) -> list[dict]:
    """Files tonight's run will convert, in order."""
    rows = con.execute(
        "SELECT * FROM files WHERE action IN ('remux','convert_p7') AND excluded=0 "
        "AND NOT (fail_size IS size AND fail_mtime IS mtime) "
        "ORDER BY queue_pos IS NULL, queue_pos, path").fetchall()
    rows = [dict(r) for r in rows]
    if only is not None:
        want = set(only)
        rows = [r for r in rows if r["path"] in want]
    return rows


class JobLog:
    def __init__(self, s: Settings, job_id: int, echo=None):
        d = s.logs / "jobs"
        d.mkdir(parents=True, exist_ok=True)
        self.path = str(d / f"{job_id}.log")
        self.lines: list[str] = []
        self.echo = echo

    def __call__(self, msg: str):
        line = f"{dt.datetime.now():%F %T} {msg}"
        self.lines.append(line)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        if self.echo:
            self.echo(line)
        else:
            log.info(msg)


@dataclass
class JobResult:
    path: str
    result: str
    message: str
    job_id: int
    swap_id: int | None = None
    plan_lines: list[str] = field(default_factory=list)


def convert_one(con, path: str, s: Settings, run_id: int | None = None, dry_run: bool = False,
                echo=None, progress=None) -> JobResult:
    """Plan, build, verify and swap one file. Caller holds the engine lock."""
    cur = con.execute("INSERT INTO jobs(run_id, path, started) VALUES(?,?,?)",
                      (run_id, path, db.now()))
    jid = cur.lastrowid
    say = JobLog(s, jid, echo)
    con.execute("UPDATE jobs SET log_path=? WHERE id=?", (say.path, jid))
    _status(state="converting", path=path, job_id=jid, stage="planning", started=time.time(),
            dry_run=dry_run)
    outer = progress

    def progress(stage, pct):
        STATUS["stage"] = stage
        if outer:
            outer(stage, pct)
    res, msg, sid, lines = FAILED, "", None, []
    job_dir = None
    try:
        plan = make_plan(path, s)
        lines = plan.lines()
        for ln in lines:
            say(ln)
        need_work, need_nas = space_needed(plan)
        fw, fn = free_bytes(str(s.work)), free_bytes(os.path.dirname(path))
        # Short of space is not a failure: skip this film tonight, keep it queued.
        if fw < need_work:
            raise Deferred(f"not enough space on the work disk: {fw >> 30} GB free, "
                           f"{need_work >> 30} GB needed (grow the container disk)")
        if fn - need_nas < s.min_free_gb_nas * (1 << 30):
            raise Deferred(f"not enough space on the share: {fn >> 30} GB free, "
                           f"{need_nas >> 30} GB needed plus {s.min_free_gb_nas} GB reserve")
        if dry_run:
            res, msg = DRY_RUN, "dry run: nothing changed"
            say(msg)
        else:
            check_not_playing(s, path)     # cheap: don't build what can't be swapped
            job_dir = str(s.work / f"job-{jid}")
            t0 = time.time()
            built = build(plan, s, job_dir, say, progress)
            say(verify(plan, built, s))
            if progress:
                progress("swap", None)
            sid = swap(con, plan, built, s, jid, say)
            res, msg = CONVERTED, f"converted in {int(time.time() - t0)}s"
            say("DONE " + msg)
            con.execute("UPDATE files SET fail_size=NULL, fail_mtime=NULL, fail_reason=NULL "
                        "WHERE path=?", (path,))
            refresh(con, path, s)
            refresh(con, plan.final, s)
    except Skip as e:
        res, msg = SKIPPED, str(e)
        say("SKIP: " + msg)
    except Deferred as e:
        res, msg = DEFERRED, str(e)
        say("DEFER: " + msg)
    except (ConvertError, SwapError, OSError) as e:
        res, msg = FAILED, str(e)
        say("ERROR: " + msg + " (original untouched)" if not isinstance(e, SwapError) else
            "ERROR: " + msg)
        try:
            if dry_run:
                raise OSError("dry run: nothing recorded")
            stt = os.stat(path)
            con.execute("UPDATE files SET fail_size=?, fail_mtime=?, fail_reason=? WHERE path=?",
                        (stt.st_size, int(stt.st_mtime), msg[:500], path))
        except OSError:
            pass
    finally:
        _status()
        if job_dir:
            shutil.rmtree(job_dir, ignore_errors=True)
        con.execute("UPDATE jobs SET ended=?, result=?, message=? WHERE id=?",
                    (db.now(), res, msg[:1000], jid))
    return JobResult(path, res, msg, jid, sid, lines)


def anyone_watching(s: Settings) -> tuple[bool | None, list[dict]]:
    """(True/False, sessions) or (None, []) if Jellyfin can't be asked."""
    jf = Jellyfin(s.jellyfin_url, s.jellyfin_key)
    if not jf.configured:
        return None, []
    try:
        np = jf.now_playing()
    except ApiError:
        return None, []
    return bool(np), np


@dataclass
class RunSummary:
    run_id: int
    converted: int = 0
    failed: int = 0
    deferred: int = 0
    skipped: int = 0
    remaining: int = 0
    stop_reason: str = ""
    jobs: list[JobResult] = field(default_factory=list)

    def line(self) -> str:
        return (f"converted={self.converted} failed={self.failed} deferred={self.deferred} "
                f"skipped={self.skipped} remaining={self.remaining}"
                + (f" ({self.stop_reason})" if self.stop_reason else ""))


def run(con, s: Settings, trigger: str = "cli", dry_run: bool = False,
        ignore_window: bool = False, only: list[str] | None = None, do_scan: bool = True,
        clock=dt.datetime.now, echo=None, progress=None, stop_flag=None,
        scan_progress=None) -> RunSummary:
    """One pass over the queue. only=[paths] is 'convert now' (ignores the window but still
    refuses to swap a file that is playing)."""
    with engine_lock(s):
        recover(con, say=echo or log.info)
        cur = con.execute("INSERT INTO runs(started, trigger, dry_run) VALUES(?,?,?)",
                          (db.now(), trigger, int(dry_run)))
        sm = RunSummary(cur.lastrowid)
        try:
            if do_scan:
                _status(state="scanning", started=time.time())

                def scan_prog(st, path):
                    STATUS.update(seen=st.seen, probed=st.probed)
                    if scan_progress:
                        scan_progress(st, path)
                try:
                    scan(con, s, progress=scan_prog)
                finally:
                    _status()
            q = queue(con, only)
            if only is not None and not q:
                sm.stop_reason = "file is not in the queue (excluded, failed, or no conversion needed)"
            for i, f in enumerate(q):
                if stop_flag and stop_flag():
                    sm.stop_reason = "stopped by request"
                    break
                if not dry_run and not ignore_window and not in_window(
                        clock(), s.window_start, s.window_stop):
                    sm.stop_reason = f"past {s.window_stop}; the rest waits for tomorrow night"
                    break
                if not dry_run and only is None:
                    watching, _ = anyone_watching(s)
                    if watching:
                        sm.stop_reason = "someone is watching Jellyfin; stopping for tonight"
                        break
                    if watching is None and s.require_jellyfin:
                        sm.stop_reason = "can't ask Jellyfin who is watching; stopping for tonight"
                        break
                if not os.path.isfile(f["path"]):
                    continue
                jr = convert_one(con, f["path"], s, sm.run_id, dry_run, echo, progress)
                sm.jobs.append(jr)
                if jr.result == CONVERTED:
                    sm.converted += 1
                elif jr.result == FAILED:
                    sm.failed += 1
                elif jr.result == DEFERRED:
                    sm.deferred += 1
                elif jr.result == SKIPPED:
                    sm.skipped += 1
                    con.execute("UPDATE files SET action='ok' WHERE path=?", (f["path"],))
            sm.remaining = len(queue(con)) if not dry_run else len(q)
        finally:
            con.execute("UPDATE runs SET ended=?, converted=?, failed=?, deferred=?, skipped=?, "
                        "remaining=?, stop_reason=? WHERE id=?",
                        (db.now(), sm.converted, sm.failed, sm.deferred, sm.skipped,
                         sm.remaining, sm.stop_reason, sm.run_id))
        log.info("SUMMARY %s", sm.line())
        return sm
