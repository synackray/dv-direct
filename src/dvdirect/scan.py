"""Walk the libraries, probe new or changed files, cache the result."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from . import db
from .probe import ProbeError, has_hdr10plus, probe
from .profile import load_profile, classify
from .settings import Settings

log = logging.getLogger("dvdirect.scan")

VIDEO_EXT = {".mkv", ".mp4", ".m4v", ".avi", ".ts", ".m2ts", ".mov", ".webm", ".wmv",
             ".mpg", ".mpeg", ".flv"}
SKIP_DIRS = {"@eaDir", "#recycle", ".trickplay", "lost+found", "extrafanart"}
MIN_SIZE = 1 * 1024 * 1024        # ignore samples and stubs under 1 MB


@dataclass
class ScanStats:
    seen: int = 0
    probed: int = 0
    removed: int = 0
    errors: int = 0


def iter_files(roots: list[str], exclude: list[str]):
    excl = [os.path.realpath(e) for e in exclude if e]
    for root in roots:
        if not os.path.isdir(root):
            log.warning("library folder not found: %s", root)
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            real = os.path.realpath(dirpath)
            if any(real == e or real.startswith(e + os.sep) for e in excl):
                dirnames[:] = []
                continue
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d not in SKIP_DIRS)
            for f in sorted(filenames):
                if f.startswith(".") or f.endswith(".partial"):
                    continue
                if os.path.splitext(f)[1].lower() not in VIDEO_EXT:
                    continue
                p = os.path.join(dirpath, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if st.st_size >= MIN_SIZE:
                    yield p, st.st_size, int(st.st_mtime)


def probe_one(con, path: str, size: int, mtime: int, s: Settings) -> dict:
    prof = load_profile(s.profile)
    row = dict(path=path, size=size, mtime=mtime, probed_at=db.now(),
               ext=os.path.splitext(path)[1].lower().lstrip("."), video=None,
               resolution=None, hdr=None, dv_profile=None, dv_compat=None, hdr10plus=None,
               audio=None, subtitles=None, flags="[]", action="ok", error=None)
    try:
        info = probe(path, s.ffprobe)
    except ProbeError as e:
        row.update(flags=db.dumps(["PROBE_ERROR"]), action="report", error=str(e))
    else:
        hp = None
        v = info.video
        if v:
            row.update(video=f"{v.codec} {v.profile}".strip(), resolution=f"{v.width}x{v.height}",
                       hdr=info.hdr, dv_profile=v.dv_profile, dv_compat=v.dv_compat)
            if s.check_hdr10plus and v.codec == "hevc" and info.hdr == "HDR10":
                hp = has_hdr10plus(path, s.ffprobe)
                row["hdr10plus"] = None if hp is None else int(hp)
        c = classify(info, prof, hp, transcode_audio=s.audio_transcode == "eac3")
        row.update(audio=",".join(a.codec for a in info.audio),
                   subtitles=",".join(x.codec for x in info.subtitles),
                   flags=db.dumps(c.flags), action=c.action)
    cols = list(row)
    upd = ", ".join(f"{k}=excluded.{k}" for k in cols if k != "path")
    con.execute(f"INSERT INTO files({', '.join(cols)}) VALUES({', '.join('?' * len(cols))}) "
                f"ON CONFLICT(path) DO UPDATE SET {upd}", [row[k] for k in cols])
    return row


def scan(con, s: Settings, full: bool = False, progress=None) -> ScanStats:
    """Probe new and changed files; forget files that are gone. full=True re-probes all."""
    st = ScanStats()
    cached = {r["path"]: (r["size"], r["mtime"]) for r in
              con.execute("SELECT path, size, mtime FROM files")}
    seen = set()
    for path, size, mtime in iter_files(s.library_paths, [s.archive_path, str(s.work)]):
        st.seen += 1
        seen.add(path)
        if not full and cached.get(path) == (size, mtime):
            continue
        row = probe_one(con, path, size, mtime, s)
        st.probed += 1
        if row["error"]:
            st.errors += 1
        if progress:
            progress(st, path)
    if progress:
        progress(st, "")
    # Only forget files under library folders that exist right now: an unmounted
    # share must not wipe exclusions and queue order.
    live = [r.rstrip("/") + "/" for r in s.library_paths if os.path.isdir(r)]
    gone = [p for p in cached if p not in seen and any(p.startswith(r) for r in live)]
    for p in gone:
        con.execute("DELETE FROM files WHERE path=?", (p,))
    st.removed = len(gone)
    log.info("scan: %d files, %d probed, %d removed, %d unreadable",
             st.seen, st.probed, st.removed, st.errors)
    return st


def refresh(con, path: str, s: Settings) -> dict | None:
    """Re-probe one file (after a swap or restore). Removes the row if the file is gone."""
    try:
        stt = os.stat(path)
    except OSError:
        con.execute("DELETE FROM files WHERE path=?", (path,))
        return None
    return probe_one(con, path, stt.st_size, int(stt.st_mtime), s)
