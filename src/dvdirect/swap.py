"""Put a verified MP4 in the library, archive the original, and undo that on request.

Every swap is journalled in the swaps table before the share is touched:
  pending -> copied (.partial written) -> archived (MKV moved) -> placed (MP4 renamed) -> done
An interrupted swap is rolled back by recover(); a finished one by restore().
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import re
import shutil

from . import db
from .convert import Built, Plan
from .integrations import ApiError, Jellyfin, notify_library
from .settings import Settings

log = logging.getLogger("dvdirect.swap")

DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class Deferred(Exception):
    """Can't swap right now (file playing, or Jellyfin can't be asked). Try next run."""


class SwapError(Exception):
    pass


def _state(con, sid: int, state: str, **extra):
    sets = ", ".join(["state=?", "updated=?"] + [f"{k}=?" for k in extra])
    con.execute(f"UPDATE swaps SET {sets} WHERE id=?", [state, db.now(), *extra.values(), sid])


def check_not_playing(s: Settings, *paths: str) -> None:
    jf = Jellyfin(s.jellyfin_url, s.jellyfin_key)
    if not jf.configured:
        if s.require_jellyfin:
            raise Deferred("Jellyfin is not configured and require_jellyfin is on; not swapping")
        return
    try:
        playing = jf.is_playing(*paths)
    except ApiError as e:
        raise Deferred(f"couldn't ask Jellyfin what is playing ({e}); not swapping") from e
    if playing:
        raise Deferred("this file is playing in Jellyfin right now; will retry next run")


def _copy_verified(src: str, dst: str) -> None:
    shutil.copyfile(src, dst)          # copyfile: no chmod/utime, which CIFS may refuse
    if os.path.getsize(src) != os.path.getsize(dst):
        raise SwapError(f"copy is incomplete: {dst}")


def _rm(p: str):
    try:
        os.unlink(p)
    except FileNotFoundError:
        pass


def _manifest(s: Settings, *cols: str) -> None:
    os.makedirs(s.archive_path, exist_ok=True)
    with open(os.path.join(s.archive_path, "manifest.tsv"), "a", encoding="utf-8") as f:
        f.write("\t".join([dt.datetime.now().strftime("%F %T"), *cols]) + "\n")


def swap(con, plan: Plan, built: Built, s: Settings, job_id: int | None, say) -> int:
    """Returns the swap id. Raises Deferred (nothing touched) or SwapError (rolled back)."""
    if not os.path.isfile(plan.src):
        raise SwapError("original vanished during processing")
    if os.stat(plan.src).st_size != plan.size:
        raise SwapError("original changed during processing")
    check_not_playing(s, plan.src)

    d = os.path.dirname(plan.src)
    partial = plan.final + ".partial"
    targets = [os.path.join(d, name) for _, name in built.sidecars]
    for t in [plan.final, *targets, plan.archive_path]:
        if os.path.lexists(t):
            raise SwapError(f"already exists, not overwriting: {t}")

    cur = con.execute(
        "INSERT INTO swaps(job_id, created, updated, state, original, final, archive_path, "
        "archive_day, sidecars, size) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (job_id, db.now(), db.now(), "pending", plan.src, plan.final, plan.archive_path,
         plan.archive_day, db.dumps(targets), plan.size))
    sid = cur.lastrowid
    try:
        say("copying MP4 to the library as .partial")
        _copy_verified(built.mp4, partial)
        _state(con, sid, "copied")
        os.makedirs(os.path.dirname(plan.archive_path), exist_ok=True)
        os.rename(plan.src, plan.archive_path)          # same share: a rename, no copy
        _state(con, sid, "archived")
        os.rename(partial, plan.final)
        _state(con, sid, "placed")
        for (local, _), t in zip(built.sidecars, targets):
            tmp = t + ".partial"
            _copy_verified(local, tmp)
            os.rename(tmp, t)
        _state(con, sid, "done")
    except Exception as e:
        say(f"ERROR during swap: {e}; rolling back")
        rollback(con, sid, say)
        raise SwapError(f"swap failed and was rolled back: {e}") from e
    _manifest(s, plan.src, plan.final, plan.archive_path, "|".join(targets))
    say("swapped: original archived, MP4 in place")
    notify_library(s, [plan.src], [plan.final], say)
    return sid


def rollback(con, sid: int, say=log.info) -> None:
    """Undo a swap that didn't finish, from whatever state it reached."""
    r = con.execute("SELECT * FROM swaps WHERE id=?", (sid,)).fetchone()
    orig, final, arch = r["original"], r["final"], r["archive_path"]
    for t in db.loads(r["sidecars"], []):
        _rm(t + ".partial")
        if r["state"] in ("placed",):
            _rm(t)
    _rm(final + ".partial")
    if not os.path.exists(orig) and os.path.exists(arch):
        os.rename(arch, orig)
        say(f"rollback: original moved back to {orig}")
    if os.path.exists(orig) and os.path.exists(final) and r["state"] in ("archived", "placed"):
        _rm(final)
    _state(con, sid, "rolled_back", note=f"rolled back from {r['state']}")


def recover(con, say=log.info) -> int:
    """At startup: roll back any swap that was interrupted. Returns how many."""
    rows = con.execute("SELECT id FROM swaps WHERE state IN "
                       "('pending','copied','archived','placed')").fetchall()
    for r in rows:
        say(f"recovering interrupted swap {r['id']}")
        rollback(con, r["id"], say)
    return len(rows)


def restore(con, sid: int, s: Settings, say=log.info) -> None:
    """Put the original back, remove the MP4 and its sidecars, exclude the file from the queue."""
    r = con.execute("SELECT * FROM swaps WHERE id=?", (sid,)).fetchone()
    if r is None:
        raise SwapError(f"no swap {sid}")
    if r["state"] != "done":
        raise SwapError(f"swap {sid} is {r['state']}, can't restore")
    orig, final, arch = r["original"], r["final"], r["archive_path"]
    if not os.path.isfile(arch):
        raise SwapError(f"archived original is gone: {arch}")
    if os.path.lexists(orig):
        raise SwapError(f"something is already at {orig}")
    check_not_playing(s, final)
    os.rename(arch, orig)
    _rm(final)
    for t in db.loads(r["sidecars"], []):
        _rm(t)
    _state(con, sid, "restored")
    con.execute("INSERT INTO files(path, size, mtime, excluded) VALUES(?, 0, 0, 1) "
                "ON CONFLICT(path) DO UPDATE SET excluded=1", (orig,))
    _manifest(s, "RESTORED", orig, final, arch)
    say(f"restored {orig} (excluded from future runs)")
    notify_library(s, [final], [orig], say)


def delete_archived(con, sid: int, s: Settings, say=log.info) -> None:
    """Delete one archived original now (no restore possible afterwards)."""
    r = con.execute("SELECT * FROM swaps WHERE id=?", (sid,)).fetchone()
    if r is None or r["state"] != "done":
        raise SwapError(f"swap {sid} is not an archived conversion")
    arch = os.path.abspath(r["archive_path"])
    base = os.path.abspath(s.archive_path).rstrip("/") + "/"
    if not arch.startswith(base):
        raise SwapError(f"refusing to delete outside the archive: {arch}")
    _rm(arch)
    _prune_empty(os.path.dirname(arch), os.path.join(base, r["archive_day"]))
    _state(con, sid, "expired", note="deleted by hand")
    say(f"deleted archived original {arch}")


def _prune_empty(d: str, stop: str) -> None:
    stop = os.path.abspath(stop)
    d = os.path.abspath(d)
    while d.startswith(stop):
        try:
            os.rmdir(d)
        except OSError:
            return
        if d == stop:
            return
        d = os.path.dirname(d)


def expired_days(s: Settings, today: dt.date | None = None) -> list[str]:
    if not os.path.isdir(s.archive_path):
        return []
    cutoff = ((today or dt.date.today()) - dt.timedelta(days=s.retention_days)).isoformat()
    return sorted(n for n in os.listdir(s.archive_path)
                  if DAY_RE.match(n) and os.path.isdir(os.path.join(s.archive_path, n))
                  and n < cutoff)


def cleanup(con, s: Settings, dry_run: bool = False, today: dt.date | None = None,
            say=log.info) -> list[str]:
    """Delete archive day-folders older than the retention. Only YYYY-MM-DD folders."""
    done = []
    for day in expired_days(s, today):
        p = os.path.join(s.archive_path, day)
        if dry_run:
            say(f"would delete {p}")
        else:
            shutil.rmtree(p)
            con.execute("UPDATE swaps SET state='expired', updated=? "
                        "WHERE archive_day=? AND state='done'", (db.now(), day))
            say(f"deleted {p}")
        done.append(p)
    return done


def days_left(archive_day: str, s: Settings, today: dt.date | None = None) -> int:
    d = dt.date.fromisoformat(archive_day)
    return (d + dt.timedelta(days=s.retention_days) - (today or dt.date.today())).days
