#!/usr/bin/env python3
"""dv-probe: gather the facts needed to decide what the next tool must handle.

Runs inside the dv-direct container with its Python (it reuses dv-direct's settings
for the library folders and the Jellyfin key). Read-only: it changes nothing.

  dv-probe.py inventory [--out /root/inventory.csv]
      One row per video file: container, codecs, profile/level, default audio,
      subtitles (forced/default), subtitle sidecars, and whether an MKV has a seek
      index (cues). Headers only, but every file is opened: expect 10-30 minutes.

  dv-probe.py watch [--out /root/playback.tsv] [--every 10]
      Polls Jellyfin and logs every playback with its play method and Jellyfin's own
      transcode reasons. Leave it running for a few days of normal family use.

  dv-probe.py now
      Prints what is playing right now and why it isn't direct playing.

  dv-probe.py summary [--inventory /root/inventory.csv] [--playback /root/playback.tsv]
      Counts per problem class, ready to paste back.
"""
from __future__ import annotations

import argparse
import collections
import csv
import datetime as dt
import json
import os
import subprocess
import sys
import time

VIDEO_EXT = {".mkv", ".mp4", ".m4v", ".avi", ".ts", ".m2ts", ".mov", ".webm", ".wmv", ".mpg",
             ".mpeg", ".flv"}
SUB_EXT = {".srt", ".ass", ".ssa", ".sup", ".sub", ".idx", ".vtt"}
CUES_ID = b"\x1c\x53\xbb\x6b"   # EBML ID of the Matroska Cues element


def settings():
    from dvdirect.settings import load, open_db
    return load(open_db())


def jellyfin():
    from dvdirect.integrations import Jellyfin
    s = settings()
    jf = Jellyfin(s.jellyfin_url, s.jellyfin_key)
    if not jf.configured:
        sys.exit("Jellyfin is not configured in dv-direct (run dv-direct-setup)")
    return jf


# --- inventory ---------------------------------------------------------------
def mkv_has_cues(path: str) -> str:
    """'yes' if the SeekHead at the start of the file points at a Cues element.
    That is what a player reads to seek; a file without it can't seek."""
    try:
        with open(path, "rb") as f:
            head = f.read(64 * 1024)
    except OSError as e:
        return f"error: {e}"
    return "yes" if CUES_ID in head else "no"


def ffprobe(path: str) -> dict:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json",
                        path], capture_output=True, text=True, timeout=180)
    if r.returncode:
        raise RuntimeError(r.stderr.strip()[:200])
    return json.loads(r.stdout)


def row_for(path: str) -> dict:
    row = {"path": path, "ext": os.path.splitext(path)[1].lower().lstrip("."),
           "size_gb": round(os.path.getsize(path) / 1024**3, 2)}
    try:
        d = ffprobe(path)
    except Exception as e:                      # keep going; record the error
        row["error"] = str(e)
        return row
    row["format"] = d.get("format", {}).get("format_name", "")
    vs = [s for s in d["streams"] if s.get("codec_type") == "video"
          and not (s.get("disposition") or {}).get("attached_pic")]
    if vs:
        v = vs[0]
        dv = next((sd for sd in v.get("side_data_list") or []
                   if "DOVI" in str(sd.get("side_data_type"))), None)
        row.update(vcodec=v.get("codec_name"), vprofile=v.get("profile"), level=v.get("level"),
                   pix_fmt=v.get("pix_fmt"), res=f"{v.get('width')}x{v.get('height')}",
                   transfer=v.get("color_transfer", ""), field_order=v.get("field_order", ""),
                   dv_profile=dv.get("dv_profile") if dv else "",
                   vtag=v.get("codec_tag_string", ""))
    au, su = [], []
    for s in d["streams"]:
        t, disp, tags = s.get("codec_type"), s.get("disposition") or {}, s.get("tags") or {}
        if t == "audio":
            au.append(f"{s.get('codec_name')}:{s.get('profile', '') or ''}:{tags.get('language', 'und')}"
                      f":{s.get('channels')}ch{':default' if disp.get('default') else ''}")
        elif t == "subtitle":
            su.append(f"{s.get('codec_name')}:{tags.get('language', 'und')}"
                      f"{':forced' if disp.get('forced') else ''}{':default' if disp.get('default') else ''}")
    row["audio"] = " | ".join(au)
    defaults = [a for a in au if a.endswith(":default")]
    row["default_audio"] = (defaults or au or [""])[0].split(":")[0]
    row["default_audio_profile"] = (defaults or au or ["::"])[0].split(":")[1] if (defaults or au) else ""
    row["subs"] = " | ".join(su)
    row["forced_or_default_image_sub"] = "yes" if any(
        x.split(":")[0] in ("hdmv_pgs_subtitle", "dvd_subtitle") and (":forced" in x or ":default" in x)
        for x in su) else ""
    base = os.path.splitext(os.path.basename(path))[0]
    side = [n for n in os.listdir(os.path.dirname(path))
            if n.startswith(base + ".") and os.path.splitext(n)[1].lower() in SUB_EXT]
    row["sidecars"] = " | ".join(n[len(base):] for n in side)
    if row["ext"] == "mkv":
        row["mkv_cues"] = mkv_has_cues(path)
    return row


FIELDS = ["path", "ext", "size_gb", "format", "vcodec", "vprofile", "level", "pix_fmt", "res",
          "transfer", "field_order", "dv_profile", "vtag", "default_audio", "default_audio_profile",
          "audio", "subs", "forced_or_default_image_sub", "sidecars", "mkv_cues", "error"]


def cmd_inventory(a):
    s = settings()
    roots = [r for r in s.library_paths if os.path.isdir(r)]
    files = []
    for root in roots:
        for dp, dn, fn in os.walk(root):
            dn[:] = [d for d in dn if not d.startswith((".", "@", "#"))]
            for f in fn:
                if os.path.splitext(f)[1].lower() in VIDEO_EXT and not f.startswith("."):
                    p = os.path.join(dp, f)
                    if os.path.getsize(p) >= a.min_mb * 1024**2:
                        files.append(p)
    files.sort()
    t0 = time.time()
    with open(a.out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, FIELDS, extrasaction="ignore")
        w.writeheader()
        for i, p in enumerate(files, 1):
            w.writerow(row_for(p))
            if i % 50 == 0 or i == len(files):
                f.flush()
                print(f"{i}/{len(files)} files, {int(time.time() - t0)}s", file=sys.stderr, flush=True)
    print(f"wrote {a.out}")


# --- playback watch ----------------------------------------------------------
def sessions_now(jf):
    out = []
    for x in jf.sessions():
        item = x.get("NowPlayingItem")
        if not item:
            continue
        ti = x.get("TranscodingInfo") or {}
        ps = x.get("PlayState") or {}
        out.append({
            "user": x.get("UserName", ""), "client": x.get("Client", ""),
            "device": x.get("DeviceName", ""), "film": item.get("Name", ""),
            "path": item.get("Path", ""), "method": ps.get("PlayMethod", ""),
            "reasons": ",".join(ti.get("TranscodeReasons") or []),
            "video_direct": ti.get("IsVideoDirect", ""), "audio_direct": ti.get("IsAudioDirect", ""),
            "out_container": ti.get("Container", ""), "out_video": ti.get("VideoCodec", ""),
            "out_audio": ti.get("AudioCodec", ""),
            "position_min": round((ps.get("PositionTicks") or 0) / 600_000_000, 1),
            "audio_index": ps.get("AudioStreamIndex", ""), "sub_index": ps.get("SubtitleStreamIndex", ""),
            "session": x.get("Id", ""),
        })
    return out


WATCH_FIELDS = ["time", "user", "client", "device", "film", "method", "reasons", "video_direct",
                "audio_direct", "out_container", "out_video", "out_audio", "audio_index",
                "sub_index", "position_min", "path"]


def cmd_watch(a):
    jf = jellyfin()
    new = not os.path.exists(a.out)
    seen: dict[str, tuple] = {}
    print(f"logging to {a.out} every {a.every}s (Ctrl+C to stop)", file=sys.stderr)
    with open(a.out, "a", encoding="utf-8") as f:
        if new:
            f.write("\t".join(WATCH_FIELDS) + "\n")
        while True:
            try:
                for s in sessions_now(jf):
                    key = (s["path"], s["method"], s["reasons"], s["audio_index"], s["sub_index"])
                    if seen.get(s["session"]) != key:        # log changes only
                        seen[s["session"]] = key
                        s["time"] = dt.datetime.now().strftime("%F %T")
                        f.write("\t".join(str(s.get(k, "")) for k in WATCH_FIELDS) + "\n")
                        f.flush()
            except Exception as e:
                print(f"{dt.datetime.now():%T} {e}", file=sys.stderr)
            time.sleep(a.every)


def cmd_now(a):
    rows = sessions_now(jellyfin())
    if not rows:
        print("nothing is playing")
    for s in rows:
        print(f"{s['film']} | {s['client']} on {s['device']} | {s['method']}"
              + (f" | reasons: {s['reasons']}" if s['reasons'] else "")
              + (f" | out: {s['out_container']} {s['out_video']} {s['out_audio']}" if s['out_container'] else "")
              + f" | audio#{s['audio_index']} sub#{s['sub_index']} | {s['position_min']} min")
        print(f"   {s['path']}")


# --- summary -----------------------------------------------------------------
def cmd_summary(a):
    if os.path.exists(a.inventory):
        rows = list(csv.DictReader(open(a.inventory, encoding="utf-8")))
        c = collections.Counter()
        for r in rows:
            c["files"] += 1
            c[f"container {r['ext']}"] += 1
            if r.get("error"):
                c["unreadable"] += 1
                continue
            c[f"video {r['vcodec']} {r['vprofile']}"] += 1
            if r["vcodec"] == "h264" and r["pix_fmt"] not in ("yuv420p", "yuvj420p"):
                c[f"PROBLEM h264 {r['pix_fmt']}"] += 1
            if r["vcodec"] not in ("hevc", "h264", "av1", "vp9"):
                c[f"PROBLEM video codec {r['vcodec']}"] += 1
            if r["field_order"] not in ("", "progressive", "unknown"):
                c["PROBLEM interlaced"] += 1
            if r["dv_profile"]:
                c[f"dv profile {r['dv_profile']} in {r['ext']}"] += 1
            c[f"default audio {r['default_audio']}{(' ' + r['default_audio_profile']) if r['default_audio_profile'] else ''}"] += 1
            if r["default_audio"] in ("truehd", "mlp") or r["default_audio"].startswith("pcm"):
                c["PROBLEM default audio TrueHD/PCM"] += 1
            if r["forced_or_default_image_sub"]:
                c["PROBLEM forced/default image subtitle"] += 1
            if r["ext"] == "mkv" and r.get("mkv_cues") == "no":
                c["PROBLEM mkv without seek index"] += 1
            if r["sidecars"]:
                c["has subtitle sidecars"] += 1
            if r["ext"] in ("avi", "wmv", "mpg", "mpeg", "flv"):
                c[f"PROBLEM legacy container {r['ext']}"] += 1
        print("== inventory")
        for k, v in sorted(c.items(), key=lambda kv: (not kv[0].startswith("PROBLEM"), -kv[1])):
            print(f"{v:6}  {k}")
    if os.path.exists(a.playback):
        rows = list(csv.DictReader(open(a.playback, encoding="utf-8"), delimiter="\t"))
        c = collections.Counter((r["method"], r["reasons"] or "-") for r in rows)
        print("\n== playback (method, Jellyfin's reasons)")
        for (m, why), v in c.most_common():
            print(f"{v:6}  {m:14} {why}")
        print("\n== not direct play, by film")
        for r in rows:
            if r["method"] != "DirectPlay":
                print(f"  {r['time']}  {r['method']:12} {r['reasons'] or '-':45} {r['film']}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("inventory"); p.add_argument("--out", default="/root/inventory.csv")
    p.add_argument("--min-mb", type=int, default=50, help="skip files smaller than this (samples, trailers)")
    p = sub.add_parser("watch"); p.add_argument("--out", default="/root/playback.tsv")
    p.add_argument("--every", type=int, default=10)
    sub.add_parser("now")
    p = sub.add_parser("summary"); p.add_argument("--inventory", default="/root/inventory.csv")
    p.add_argument("--playback", default="/root/playback.tsv")
    a = ap.parse_args()
    {"inventory": cmd_inventory, "watch": cmd_watch, "now": cmd_now, "summary": cmd_summary}[a.cmd](a)


if __name__ == "__main__":
    main()
