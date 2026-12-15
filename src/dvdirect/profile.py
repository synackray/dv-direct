"""Target device profiles (rules as data) and file classification."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .probe import MediaInfo

PROFILE_DIR = Path(__file__).parent / "profiles"

IMAGE_SUBS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle"}

# Actions, in the order the queue cares about.
OK, REMUX, CONVERT_P7, REPORT = "ok", "remux", "convert_p7", "report"

FLAG_TEXT = {
    "DV_IN_MKV": "Dolby Vision in MKV: remux to MP4",
    "DV_P7": "Dolby Vision Profile 7: convert to 8.1, then MP4",
    "DV_P7_NOT_MKV": "Dolby Vision Profile 7 outside MKV: not handled, check by hand",
    "DV_P5": "Profile 5: no HDR10 fallback, must stay Dolby Vision",
    "DV_P8_NO_FALLBACK": "Profile 8 with no HDR10-compatible base layer",
    "DV_OTHER": "Dolby Vision profile not handled",
    "NO_MP4_AUDIO": "No audio track that MP4 can hold: needs manual handling",
    "NO_TV_AUDIO": "No audio track the TV can play",
    "HDR10PLUS": "HDR10+ present (kept, harmless)",
    "TRUEHD": "TrueHD present",
    "PCM": "PCM audio present",
    "AUDIO_TRANSCODE": "Audio MP4 can't hold (TrueHD/PCM) is converted to E-AC3; nothing else is re-encoded",
    "IMAGE_SUBS": "PGS/VobSub subtitles (become .sup/.idx sidecars when converted)",
    "INTERLACED": "Interlaced video",
    "NO_AUDIO": "No audio stream",
    "NO_VIDEO": "No video stream",
    "PROBE_ERROR": "ffprobe can't read the file",
}
REPORT_PREFIXES = ("VIDEO_CODEC_", "CONTAINER_")


def describe(flag: str) -> str:
    if flag.startswith("VIDEO_CODEC_"):
        return f"Video codec the TV can't decode ({flag[12:].lower()}): out of scope"
    if flag.startswith("CONTAINER_"):
        return f"Container the TV can't direct play ({flag[10:].lower()}): out of scope"
    return FLAG_TEXT.get(flag, flag)


@dataclass
class Profile:
    id: str
    name: str
    video_ok: set[str]
    h264_pix_fmts: set[str]
    containers: set[str]
    dv_ok_containers: set[str]
    dv_remux_containers: set[str]
    dv_remux_profiles: set[int]
    dv_convert_profiles: set[int]
    audio_tv_ok: set[str]
    audio_mp4_keep: set[str]
    raw: dict = field(default_factory=dict, repr=False)


def load_profile(pid: str) -> Profile:
    p = PROFILE_DIR / f"{pid}.toml"
    if not p.is_file():
        raise ValueError(f"unknown target profile: {pid}")
    d = tomllib.loads(p.read_text())
    v, dv, a = d["video"], d["dolby_vision"], d["audio"]
    return Profile(
        id=d["id"], name=d["name"], video_ok=set(v["ok"]), h264_pix_fmts=set(v["h264_pix_fmts"]),
        containers=set(v["containers"]), dv_ok_containers=set(dv["ok_containers"]),
        dv_remux_containers=set(dv["remux_containers"]),
        dv_remux_profiles=set(dv["remux_profiles"]),
        dv_convert_profiles=set(dv["convert_profiles"]),
        audio_tv_ok=set(a["tv_ok"]), audio_mp4_keep=set(a["mp4_keep"]), raw=d)


def list_profiles() -> list[tuple[str, str]]:
    out = []
    for p in sorted(PROFILE_DIR.glob("*.toml")):
        d = tomllib.loads(p.read_text())
        out.append((d["id"], d["name"]))
    return out


@dataclass
class Classification:
    action: str
    flags: list[str]


def classify(info: MediaInfo, prof: Profile, hdr10plus: bool | None = None,
             transcode_audio: bool = True) -> Classification:
    ext = os.path.splitext(info.path)[1].lower().lstrip(".")
    flags: list[str] = []
    action = OK

    if ext not in prof.containers:
        flags.append("CONTAINER_" + ext.upper())

    v = info.video
    if v is None:
        flags.append("NO_VIDEO")
    else:
        if v.codec not in prof.video_ok:
            flags.append("VIDEO_CODEC_" + v.codec.upper())
        elif v.codec == "h264" and v.pix_fmt and v.pix_fmt not in prof.h264_pix_fmts:
            flags.append("VIDEO_CODEC_H264_" + v.pix_fmt.upper())
        if v.field_order and v.field_order not in ("progressive", "unknown"):
            flags.append("INTERLACED")
        if v.dv_profile is not None:
            p = v.dv_profile
            if p == 5:
                flags.append("DV_P5")
            if p == 8 and v.dv_compat == 0:
                flags.append("DV_P8_NO_FALLBACK")
            if v.codec != "hevc":
                pass                                     # AV1 DV etc: TV handles or it's out of scope
            elif p in prof.dv_convert_profiles:
                if ext in prof.dv_remux_containers:
                    flags.append("DV_P7")
                    action = CONVERT_P7
                else:
                    flags.append("DV_P7_NOT_MKV")
            elif p in prof.dv_remux_profiles:
                if ext in prof.dv_remux_containers:
                    flags.append("DV_IN_MKV")
                    action = REMUX
            else:
                flags.append("DV_OTHER")
        if hdr10plus:
            flags.append("HDR10PLUS")

    codecs = [a.codec for a in info.audio]
    if not info.audio:
        flags.append("NO_AUDIO")
    elif not any(c in prof.audio_tv_ok for c in codecs):
        flags.append("NO_TV_AUDIO")
    if "truehd" in codecs:
        flags.append("TRUEHD")
    if any(c.startswith("pcm_") for c in codecs):
        flags.append("PCM")
    if any(c not in prof.audio_mp4_keep for c in codecs) and \
            action in (REMUX, CONVERT_P7) and transcode_audio:
        flags.append("AUDIO_TRANSCODE")
    if any(s.codec in IMAGE_SUBS for s in info.subtitles):
        flags.append("IMAGE_SUBS")

    if action in (REMUX, CONVERT_P7) and info.audio and not transcode_audio and \
            not any(c in prof.audio_mp4_keep for c in codecs):
        flags.append("NO_MP4_AUDIO")
        action = REPORT

    if action == OK and any(f.startswith(REPORT_PREFIXES) or f in
                            ("DV_P7_NOT_MKV", "DV_OTHER", "NO_VIDEO", "NO_TV_AUDIO")
                            for f in flags):
        action = REPORT
    return Classification(action=action, flags=flags)
