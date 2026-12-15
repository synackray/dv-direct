"""dv-direct command line. Same engine and database as the web UI.

  dv-direct scan [--full]              probe new/changed files
  dv-direct list [--all|--status S]    what needs converting (or everything)
  dv-direct plan <file>                show exactly what would happen to one file
  dv-direct run [--dry-run] [--now]    one pass over the queue (--now ignores the night window)
  dv-direct convert <file> [--dry-run] convert one file now (still checks Jellyfin)
  dv-direct retry <file>|--all         put failed files back in the queue
  dv-direct archive                    archived originals and days left
  dv-direct restore <swap-id>          put an original back
  dv-direct cleanup [--list]           delete archive folders past retention
  dv-direct settings [key=value ...]   show or change settings
  dv-direct test                       check tools and connections
  dv-direct password                   set the web UI login
  dv-direct serve                      run the web UI and scheduler
"""
from __future__ import annotations

import argparse
import json
import logging
import shutil
import subprocess
import sys

from . import __version__, db
from .convert import ConvertError, Skip, make_plan
from .integrations import ApiError, Arr, Jellyfin
from .profile import describe
from .runner import Busy, engine_lock, queue, run
from .scan import scan
from .settings import Settings, load, open_db, save
from .swap import SwapError, cleanup, days_left, restore


def _gb(n) -> str:
    return f"{(n or 0) / 1024**3:.1f} GB"


def scan_progress(verbose: bool = False):
    """Progress for long scans: every file with -v, otherwise a line every 25 files."""
    def prog(st, path):
        if not path:
            return
        if verbose:
            print(f"  [{st.probed}] {path}", file=sys.stderr, flush=True)
        elif st.probed % 25 == 0:
            print(f"  scanning: {st.seen} files seen, {st.probed} read", file=sys.stderr, flush=True)
    return prog


def cmd_scan(con, s, a):
    st = scan(con, s, full=a.full, progress=scan_progress(a.verbose))
    q = queue(con)
    print(f"{st.seen} files, {st.probed} probed, {st.removed} gone, {st.errors} unreadable; "
          f"{len(q)} to convert ({_gb(sum(r['size'] for r in q))})")


def cmd_list(con, s, a):
    if a.all or a.status:
        rows = [dict(r) for r in con.execute("SELECT * FROM files ORDER BY path")]
        if a.status:
            rows = [r for r in rows if r["action"] == a.status]
    else:
        rows = queue(con)
    for r in rows:
        flags = db.loads(r["flags"], [])
        dv = f"P{r['dv_profile']}" if r["dv_profile"] is not None else "--"
        print(f"{r['action']:<10} {dv:<4} {_gb(r['size']):>9}  {r['path']}")
        if a.verbose:
            for fl in flags:
                print(f"{'':16}- {describe(fl)}")
    print(f"{len(rows)} file(s), {_gb(sum(r['size'] for r in rows))}")


def cmd_plan(con, s, a):
    try:
        p = make_plan(a.file, s)
    except Skip as e:
        print(f"SKIP: {e}")
        return 10
    except ConvertError as e:
        print(f"ERROR: {e}")
        return 1
    print("\n".join(p.lines()))


def cmd_run(con, s, a, only=None):
    sm = run(con, s, trigger="cli", dry_run=a.dry_run, ignore_window=a.now or only is not None,
             only=only, echo=print, scan_progress=scan_progress(a.verbose))
    print("SUMMARY " + sm.line())
    return 0 if sm.failed == 0 else 1


def cmd_convert(con, s, a):
    import os
    path = os.path.abspath(a.file)
    scan_row = con.execute("SELECT 1 FROM files WHERE path=?", (path,)).fetchone()
    if not scan_row:
        from .scan import refresh
        refresh(con, path, s)
    return cmd_run(con, s, a, only=[path])


def cmd_retry(con, s, a):
    import os
    if a.all:
        n = con.execute("UPDATE files SET fail_size=NULL, fail_mtime=NULL, fail_reason=NULL "
                        "WHERE fail_size IS NOT NULL").rowcount
    else:
        n = con.execute("UPDATE files SET fail_size=NULL, fail_mtime=NULL, fail_reason=NULL, "
                        "excluded=0 WHERE path=?", (os.path.abspath(a.file),)).rowcount
    print(f"{n} file(s) back in the queue")


def cmd_archive(con, s, a):
    rows = con.execute("SELECT * FROM swaps WHERE state='done' ORDER BY id").fetchall()
    for r in rows:
        print(f"{r['id']:>4}  {days_left(r['archive_day'], s):>3}d left  {_gb(r['size']):>9}  "
              f"{r['original']}")
    print(f"{len(rows)} archived original(s), {_gb(sum(r['size'] or 0 for r in rows))}")


def cmd_restore(con, s, a):
    with engine_lock(s):
        restore(con, a.swap_id, s, say=print)


def cmd_cleanup(con, s, a):
    with engine_lock(s):
        done = cleanup(con, s, dry_run=a.list, say=print)
    if not done:
        print("nothing past retention")


def cmd_settings(con, s, a):
    if a.pairs:
        changes = {}
        for p in a.pairs:
            k, _, v = p.partition("=")
            changes[k.strip()] = v
        s = save(con, **changes)
    print(json.dumps(s.public(), indent=2))


def cmd_test(con, s, a):
    ok = True
    for name in ("ffmpeg", "ffprobe", "mkvmerge", "mkvextract", "dovi_tool"):
        exe = getattr(s, name)
        path = shutil.which(exe)
        if not path:
            print(f"MISSING  {name} ({exe})")
            ok = False
            continue
        flag = "-version" if name.startswith("ff") else "--version"
        out = subprocess.run([path, flag], capture_output=True, text=True).stdout.splitlines()
        print(f"OK       {name}: {out[0] if out else path}")
    for label, svc in (("Jellyfin", Jellyfin(s.jellyfin_url, s.jellyfin_key)),
                       ("Radarr", Arr(s.radarr_url, s.radarr_key, "movie")),
                       ("Sonarr", Arr(s.sonarr_url, s.sonarr_key, "series"))):
        if not svc.configured:
            print(f"--       {label}: not configured")
            continue
        try:
            print(f"OK       {label}: {svc.test()}")
        except ApiError as e:
            print(f"FAIL     {label}: {e}")
            ok = False
    s.work.mkdir(parents=True, exist_ok=True)
    import os
    if not os.path.isdir(s.archive_path) and os.path.isdir(os.path.dirname(s.archive_path)):
        os.makedirs(s.archive_path, exist_ok=True)
    for p in s.library_paths + [s.archive_path, str(s.work)]:
        print(f"{'OK' if shutil.os.path.isdir(p) else 'MISSING':<8} {p}"
              + (f" ({_gb(shutil.disk_usage(p).free)} free)" if shutil.os.path.isdir(p) else ""))
    return 0 if ok else 1


def cmd_password(con, s, a):
    import getpass
    from .web.auth import hash_password
    user = a.user or s.admin_user
    pw = a.stdin and sys.stdin.readline().rstrip("\n")
    if not pw:
        pw = getpass.getpass(f"New web UI password for {user}: ")
        if pw != getpass.getpass("Again: "):
            print("passwords don't match", file=sys.stderr)
            return 1
    if len(pw) < 8:
        print("use at least 8 characters", file=sys.stderr)
        return 1
    save(con, admin_user=user, admin_password_hash=hash_password(pw))
    print(f"web UI password set for {user}")


def cmd_serve(con, s, a):
    logging.getLogger().setLevel(logging.INFO)
    try:
        from .web.app import serve
    except ImportError:
        from .daemon import serve_scheduler_only
        logging.getLogger("dvdirect").info("web UI not available; running the scheduler only")
        con.close()
        return serve_scheduler_only()
    con.close()
    serve(host=a.host, port=a.port)


def main(argv=None):
    # "pct exec" runs with PATH=/sbin:/bin:/usr/sbin:/usr/bin; the tools may live in /usr/local/bin.
    import os
    if "/usr/local/bin" not in os.environ.get("PATH", "").split(":"):
        os.environ["PATH"] = "/usr/local/bin:" + os.environ.get("PATH", "/usr/bin:/bin")
    ap = argparse.ArgumentParser(prog="dv-direct", description=__doc__.split("\n")[0])
    ap.add_argument("--version", action="version", version=__version__)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-v", "--verbose", action="store_true", help="more detail")
    sub = ap.add_subparsers(dest="cmd", required=True)
    _add = sub.add_parser
    sub.add_parser = lambda name, **kw: _add(name, parents=[common], **kw)
    p = sub.add_parser("scan"); p.add_argument("--full", action="store_true")
    p = sub.add_parser("list"); p.add_argument("--all", action="store_true")
    p.add_argument("--status", choices=["ok", "remux", "convert_p7", "report"])
    p = sub.add_parser("plan"); p.add_argument("file")
    p = sub.add_parser("run"); p.add_argument("--dry-run", action="store_true")
    p.add_argument("--now", action="store_true", help="ignore the night window")
    p = sub.add_parser("convert"); p.add_argument("file"); p.add_argument("--dry-run", action="store_true")
    p.set_defaults(now=True)
    p = sub.add_parser("retry", help="put failed (or excluded) files back in the queue")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("file", nargs="?")
    g.add_argument("--all", action="store_true", help="every failed file")
    sub.add_parser("archive")
    p = sub.add_parser("restore"); p.add_argument("swap_id", type=int)
    p = sub.add_parser("cleanup"); p.add_argument("--list", action="store_true")
    p = sub.add_parser("settings"); p.add_argument("pairs", nargs="*", metavar="key=value")
    sub.add_parser("test")
    p = sub.add_parser("password", help="set the web UI login")
    p.add_argument("--user")
    p.add_argument("--stdin", action="store_true", help="read the password from stdin")
    p = sub.add_parser("serve"); p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8095)
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO if a.verbose else logging.WARNING,
                        format="%(asctime)s %(name)s: %(message)s")
    con = open_db()
    s = load(con)
    fn = globals()["cmd_" + a.cmd]
    try:
        return fn(con, s, a) or 0
    except Busy as e:
        print(f"busy: {e}", file=sys.stderr)
        return 75
    except (SwapError, KeyError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
