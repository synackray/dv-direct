"""Read media headers with ffprobe and mkvmerge."""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field


class ProbeError(RuntimeError):
    pass


@dataclass
class Audio:
    index: int          # absolute stream index
    rel: int            # index among audio streams
    codec: str
    language: str
    title: str
    default: bool
    channels: int | None = None
    duration: float | None = None


@dataclass
class Video:
    index: int
    codec: str
    profile: str
    pix_fmt: str
    width: int | None
    height: int | None
    transfer: str
    field_order: str
    dv_profile: int | None
    dv_compat: int | None
    frames: int | None   # from the MKV statistics tag or the MP4 sample count
    fps: str
    duration: float | None = None


@dataclass
class Subtitle:
    index: int
    codec: str
    language: str


@dataclass
class Chapter:
    start: float
    end: float
    title: str


@dataclass
class MediaInfo:
    path: str
    duration: float | None
    video: Video | None
    audio: list[Audio] = field(default_factory=list)
    subtitles: list[Subtitle] = field(default_factory=list)
    title: str = ""
    chapters: list[Chapter] = field(default_factory=list)

    @property
    def hdr(self) -> str:
        if not self.video:
            return ""
        return {"smpte2084": "HDR10", "arib-std-b67": "HLG"}.get(self.video.transfer, "SDR")


def _run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as e:
        raise ProbeError(f"missing tool: {cmd[0]}") from e
    except subprocess.TimeoutExpired as e:
        raise ProbeError(f"{cmd[0]} timed out after {timeout}s") from e


def ffprobe_json(path: str, ffprobe: str = "ffprobe", timeout: int = 120) -> dict:
    r = _run([ffprobe, "-v", "error", "-show_format", "-show_streams", "-show_chapters",
              "-of", "json", path], timeout)
    if r.returncode != 0:
        raise ProbeError((r.stderr or "ffprobe failed").strip()[:300])
    return json.loads(r.stdout)


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _frames(s: dict) -> int | None:
    tags = s.get("tags") or {}
    for k, v in tags.items():
        if k.upper().startswith("NUMBER_OF_FRAMES"):
            return _int(v)
    return _int(s.get("nb_frames"))


GENERIC_HANDLERS = {"SoundHandler", "VideoHandler", "SubtitleHandler", "Core Media Audio",
                    "Core Media Video", "ISO Media file produced by Google Inc.", ""}


def _title(tags: dict) -> str:
    """MKV keeps track names in 'title'; MP4 (as ffmpeg writes it) in 'handler_name'."""
    t = tags.get("title") or ""
    if not t and tags.get("handler_name", "") not in GENERIC_HANDLERS:
        t = tags["handler_name"]
    return t


def _stream_duration(s: dict) -> float | None:
    """Length of one track.

    mkvmerge writes a DURATION tag (HH:MM:SS.nnnnnnnnn) on every track. Read it first:
    Matroska has no per-track length field, so for some MKV tracks ffprobe fills in
    "duration" with the length of the whole file. MP4 has no such tag and stores a real
    length per track.
    """
    for k, v in (s.get("tags") or {}).items():
        if k.upper().startswith("DURATION"):
            try:
                h, m, sec = v.split(":")
                return int(h) * 3600 + int(m) * 60 + float(sec)
            except ValueError:
                pass
    try:
        return float(s["duration"])
    except (KeyError, TypeError, ValueError):
        return None


def parse(path: str, data: dict) -> MediaInfo:
    streams = data.get("streams", [])
    fmt = data.get("format", {})
    dur = fmt.get("duration")
    info = MediaInfo(path=path, duration=float(dur) if dur else None, video=None,
                     title=(fmt.get("tags") or {}).get("title", ""))
    for c in data.get("chapters", []):
        try:
            info.chapters.append(Chapter(float(c["start_time"]), float(c["end_time"]),
                                         (c.get("tags") or {}).get("title", "")))
        except (KeyError, TypeError, ValueError):
            pass
    info.chapters.sort(key=lambda c: c.start)
    for s in streams:
        if s.get("codec_type") != "video" or (s.get("disposition") or {}).get("attached_pic"):
            continue
        dvp = dvc = None
        for sd in s.get("side_data_list") or []:
            if "DOVI" in str(sd.get("side_data_type", "")):
                dvp, dvc = _int(sd.get("dv_profile")), _int(sd.get("dv_bl_signal_compatibility_id"))
                break
        info.video = Video(
            index=s["index"], codec=s.get("codec_name", "?"), profile=str(s.get("profile", "")),
            pix_fmt=s.get("pix_fmt", ""), width=s.get("width"), height=s.get("height"),
            transfer=s.get("color_transfer", ""), field_order=s.get("field_order", ""),
            dv_profile=dvp, dv_compat=dvc, frames=_frames(s),
            fps=s.get("avg_frame_rate") or s.get("r_frame_rate") or "",
            duration=_stream_duration(s))
        break
    rel = 0
    for s in streams:
        if s.get("codec_type") == "audio":
            tags = s.get("tags") or {}
            info.audio.append(Audio(
                index=s["index"], rel=rel, codec=s.get("codec_name", "?"),
                language=tags.get("language", "und"), title=_title(tags),
                default=bool((s.get("disposition") or {}).get("default")),
                channels=s.get("channels"), duration=_stream_duration(s)))
            rel += 1
        elif s.get("codec_type") == "subtitle":
            info.subtitles.append(Subtitle(index=s["index"], codec=s.get("codec_name", "?"),
                                           language=(s.get("tags") or {}).get("language", "und")))
    return info


def probe(path: str, ffprobe: str = "ffprobe", timeout: int = 120) -> MediaInfo:
    return parse(path, ffprobe_json(path, ffprobe, timeout))


def has_hdr10plus(path: str, ffprobe: str = "ffprobe", timeout: int = 120) -> bool | None:
    """Look at the first frames' side data. None when it can't tell."""
    try:
        r = _run([ffprobe, "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#5",
                  "-show_frames", "-show_entries", "frame=side_data_list", "-of", "json", path],
                 timeout)
    except ProbeError:
        return None
    if r.returncode != 0:
        return None
    return "SMPTE2094-40" in r.stdout or "HDR10+" in r.stdout


def mkv_tracks(path: str, mkvmerge: str = "mkvmerge", timeout: int = 120) -> list[dict]:
    r = _run([mkvmerge, "-J", path], timeout)
    if r.returncode not in (0, 1):
        raise ProbeError((r.stdout or r.stderr or "mkvmerge -J failed").strip()[:300])
    return json.loads(r.stdout).get("tracks", [])
