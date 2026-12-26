"""Plan, build and verify one lossless MKV -> MP4 conversion. Nothing here touches the library."""
from __future__ import annotations

import datetime as dt
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .probe import Chapter, MediaInfo, ProbeError, mkv_tracks, probe
from .profile import CONVERT_P7, REMUX, classify, load_profile
from .settings import Settings


class Skip(Exception):
    """The file doesn't need converting (exit 10 in the old scripts)."""


class ConvertError(Exception):
    """Something went wrong; the original is untouched."""


SUB_EXT = {"S_TEXT/UTF8": "srt", "S_TEXT/ASCII": "srt", "S_TEXT/ASS": "ass",
           "S_TEXT/SSA": "ass", "S_HDMV/PGS": "sup", "S_VOBSUB": "sub"}


@dataclass
class AudioPlan:
    index: int
    codec: str
    language: str
    title: str
    default: bool
    transcode: bool = False      # True: converted to E-AC3 (MP4 can't hold the source codec)
    channels: int | None = None  # output channels when transcoding
    bitrate: str = ""
    src_channels: int | None = None

    @property
    def out_title(self) -> str:
        if not self.transcode:
            return self.title
        if self.title:
            return f"{self.title} [E-AC3]"
        name = CODEC_NAMES.get(self.codec, "PCM" if self.codec.startswith("pcm_") else self.codec.upper())
        layout = LAYOUTS.get(self.src_channels or 0, f"{self.src_channels}ch" if self.src_channels else "")
        return f"{name} {layout} [E-AC3]".replace("  ", " ")


CODEC_NAMES = {"truehd": "TrueHD", "mlp": "MLP", "vorbis": "Vorbis", "wmapro": "WMA Pro"}
LAYOUTS = {1: "1.0", 2: "2.0", 6: "5.1", 7: "6.1", 8: "7.1"}


def eac3_settings(channels: int | None) -> tuple[int, str]:
    """E-AC3 in ffmpeg goes up to 5.1; 7.1 is downmixed."""
    ch = min(channels or 2, 6)
    rate = "768k" if ch >= 6 else "448k" if ch > 2 else "224k" if ch == 2 else "128k"
    return ch, rate


@dataclass
class SubPlan:
    track_id: int
    codec_id: str
    name: str            # file name of the sidecar (for VobSub: the .sub; mkvextract adds .idx)
    language: str
    forced: bool
    sdh: bool

    @property
    def files(self) -> list[str]:
        if self.name.endswith(".sub"):
            return [self.name[:-4] + ".idx", self.name]
        return [self.name]


@dataclass
class Plan:
    src: str
    final: str
    rel: str
    archive_day: str
    archive_path: str
    size: int
    dv_profile: int
    convert_p7: bool
    video_index: int
    fps: str
    duration: float | None
    frames: int | None
    audio: list[AudioPlan] = field(default_factory=list)
    audio_dropped: list[str] = field(default_factory=list)
    subs: list[SubPlan] = field(default_factory=list)
    subs_skipped: list[str] = field(default_factory=list)
    subs_filtered: int = 0
    chapters: list[Chapter] = field(default_factory=list)
    video_duration: float | None = None

    def lines(self) -> list[str]:
        out = [f"IN       {self.src}",
               f"OUT      {self.final}",
               f"ARCHIVE  {self.archive_path}",
               f"VIDEO    DV profile {self.dv_profile}" +
               (" -> 8.1 (dovi_tool -m 2, EL discarded)" if self.convert_p7 else " (copied)")]
        for i, a in enumerate(self.audio):
            what = (f"convert {a.codec} -> eac3 {a.channels}ch {a.bitrate}" if a.transcode
                    else f"keep {a.codec}")
            out.append(f"AUDIO {i}  {what} {a.language}" +
                       (f' "{a.title}"' if a.title else "") + (" [default]" if a.default else ""))
        for d in self.audio_dropped:
            out.append(f"AUDIO    drop {d}")
        for sp in self.subs:
            out.append(f"SUB      {' + '.join(sp.files)}")
        for x in self.subs_skipped:
            out.append(f"SUB      not extracted: {x}")
        if self.subs_filtered:
            out.append(f"SUB      {self.subs_filtered} track(s) in other languages left out")
        return out


@dataclass
class Built:
    mp4: str
    sidecars: list[tuple[str, str]]   # (local path, file name for the library)
    log: list[str] = field(default_factory=list)


def _safe_token(s: str) -> str:
    return re.sub(r"[^\w\- ]+", "", s).strip().replace(" ", "-")[:40]


def make_plan(path: str, s: Settings, info: MediaInfo | None = None,
              today: dt.date | None = None) -> Plan:
    path = os.path.abspath(path)
    if not path.lower().endswith(".mkv"):
        raise Skip(f"not an MKV: {path}")
    arch = os.path.abspath(s.archive_path)
    if path.startswith(arch.rstrip("/") + "/"):
        raise Skip("inside the archive folder")
    if not os.path.isfile(path):
        raise ConvertError(f"not a file: {path}")
    root = os.path.abspath(s.media_root).rstrip("/") + "/"
    if not path.startswith(root):
        raise ConvertError(f"file is not under {s.media_root}")
    try:
        info = info or probe(path, s.ffprobe)
    except ProbeError as e:
        raise ConvertError(f"ffprobe failed: {e}") from e
    prof = load_profile(s.profile)
    transcode = s.audio_transcode == "eac3"
    c = classify(info, prof, transcode_audio=transcode)
    v = info.video
    if c.action not in (REMUX, CONVERT_P7):
        if "NO_MP4_AUDIO" in c.flags:
            raise ConvertError("no MP4-compatible audio track; needs manual handling")
        if v is None:
            raise Skip("no video stream")
        if v.codec != "hevc":
            raise Skip(f"video is {v.codec}, not HEVC")
        if v.dv_profile is None:
            raise Skip("no Dolby Vision")
        raise Skip(f"Dolby Vision profile {v.dv_profile} not handled")

    d, base = os.path.dirname(path), os.path.splitext(os.path.basename(path))[0]
    final = os.path.join(d, base + ".mp4")
    if os.path.lexists(final):
        raise ConvertError(f"target already exists: {final}")
    rel = path[len(root):]
    day = (today or dt.date.today()).isoformat()

    # Every audio track is kept in order: copied if MP4 can hold it, else converted to
    # E-AC3 (or dropped, if audio_transcode is "drop").
    keep = [a for a in info.audio if a.codec in prof.audio_mp4_keep or transcode]
    dropped = [f"{a.codec} {a.language}" + (f' "{a.title}"' if a.title else "")
               for a in info.audio if a not in keep]
    # Default track: the first kept track that was default in the MKV, else the first kept.
    dflt = next((a for a in keep if a.default), keep[0] if keep else None)
    audio = []
    for a in keep:
        ap = AudioPlan(a.index, a.codec, a.language, a.title, a is dflt, src_channels=a.channels)
        if a.codec not in prof.audio_mp4_keep:
            ap.transcode = True
            ap.channels, ap.bitrate = eac3_settings(a.channels)
        audio.append(ap)

    # MP4 chapters must start at 0. ffmpeg shifts a first chapter that starts later
    # (a lone "Credits" chapter at 1:12:40 lands at 0:00, and Jellyfin then offers
    # "Skip Outro" from the opening logo). Keep the real times and add a chapter from
    # 0 to the first one instead. It needs a name: ffmpeg fills an unnamed chapter with
    # the original's first chapter name ("Credits" again).
    chapters = list(info.chapters)
    if chapters and chapters[0].start > 0.5:
        chapters.insert(0, Chapter(0.0, chapters[0].start, "Chapter 1"))

    # Expected length of the MP4: the longest video or audio track that goes into it.
    # The MKV's own length can be longer (a subtitle track that runs past the end),
    # and subtitles don't go into the MP4.
    lengths = [x.duration for x in [v, *keep]]
    expected = max(lengths) if lengths and None not in lengths else info.duration

    plan = Plan(src=path, final=final, rel=rel, archive_day=day, chapters=chapters,
                archive_path=os.path.join(arch, day, rel), size=os.path.getsize(path),
                dv_profile=v.dv_profile, convert_p7=c.action == CONVERT_P7,
                video_index=v.index, fps=v.fps, duration=expected, frames=v.frames,
                audio=audio, audio_dropped=dropped, video_duration=v.duration)

    # Subtitles -> sidecars named <file>.<lang>[.<n>][.sdh][.forced].<ext>
    want = {x.strip().lower() for x in s.subtitle_languages.split(",") if x.strip()}
    taken = {n.lower() for n in os.listdir(d)}
    try:
        tracks = mkv_tracks(path, s.mkvmerge)
    except ProbeError as e:
        raise ConvertError(f"mkvmerge -J failed: {e}") from e
    for t in tracks:
        if t.get("type") != "subtitles":
            continue
        p = t.get("properties", {})
        codec = p.get("codec_id", "?")
        ext = SUB_EXT.get(codec)
        lang = p.get("language") or "und"
        if not ext:
            plan.subs_skipped.append(f"track {t['id']} ({codec})")
            continue
        forced, sdh = bool(p.get("forced_track")), bool(p.get("flag_hearing_impaired"))
        ietf = (p.get("language_ietf") or "").split("-")[0].lower()
        if want and not forced and lang != "und" and lang.lower() not in want and ietf not in want:
            plan.subs_filtered += 1
            continue
        n = 1
        while True:
            parts = [base] + ([lang] if lang != "und" else []) + ([str(n)] if n > 1 else [])
            parts += ["sdh"] if sdh else []
            parts += ["forced"] if forced else []
            sp = SubPlan(t["id"], codec, ".".join(parts) + "." + ext, lang, forced, sdh)
            if not any(f.lower() in taken for f in sp.files):
                break
            n += 1
        taken.update(f.lower() for f in sp.files)
        plan.subs.append(sp)
    return plan


def space_needed(plan: Plan) -> tuple[int, int]:
    """(bytes on the work disk, bytes on the share) the conversion needs."""
    # P7 peak: p81.hevc + video.mkv, then video.mkv + out.mp4 (about 2x the video).
    work = int(plan.size * (2.1 if plan.convert_p7 else 1.1))
    return work, int(plan.size * 1.02)


class Runner:
    """Runs external tools, logging the commands and the tail of any error."""

    def __init__(self, log):
        self.log = log

    def __call__(self, cmd: list[str], ok=(0,), timeout: int | None = None):
        self.log("$ " + " ".join(_q(c) for c in cmd))
        with tempfile.TemporaryFile("w+") as err:
            try:
                r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=err, timeout=timeout)
            except FileNotFoundError as e:
                raise ConvertError(f"missing tool: {cmd[0]}") from e
            if r.returncode not in ok:
                err.seek(0)
                tail = err.read()[-2000:].strip()
                raise ConvertError(f"{os.path.basename(cmd[0])} exited {r.returncode}: {tail}")


    def pipe(self, first: list[str], second: list[str], ok2=(0,)):
        """first | second, without a temporary file. Both must succeed."""
        self.log("$ " + " ".join(_q(c) for c in first) + " | " + " ".join(_q(c) for c in second))
        with tempfile.TemporaryFile("w+") as e1, tempfile.TemporaryFile("w+") as e2:
            try:
                p1 = subprocess.Popen(first, stdout=subprocess.PIPE, stderr=e1)
                p2 = subprocess.Popen(second, stdin=p1.stdout, stdout=subprocess.DEVNULL, stderr=e2)
            except FileNotFoundError as e:
                raise ConvertError(f"missing tool: {e.filename}") from e
            p1.stdout.close()          # so p1 gets SIGPIPE if p2 exits early
            r2, r1 = p2.wait(), p1.wait()
            for cmd, rc, err, ok in ((first, r1, e1, (0,)), (second, r2, e2, ok2)):
                if rc not in ok:
                    err.seek(0)
                    tail = err.read()[-2000:].strip()
                    raise ConvertError(f"{os.path.basename(cmd[0])} exited {rc}: {tail}")


def _q(s: str) -> str:
    return s if re.fullmatch(r"[\w@%+=:,./-]+", s) else "'" + s.replace("'", "'\\''") + "'"


def build(plan: Plan, s: Settings, job_dir: str, log, progress=None) -> Built:
    """Make the MP4 and sidecars in job_dir (local disk). Raises ConvertError."""
    run = Runner(log)
    job = Path(job_dir)
    job.mkdir(parents=True, exist_ok=True)

    # 1. Video source
    video_src, vmap = plan.src, f"0:{plan.video_index}"
    if plan.convert_p7:
        if not re.fullmatch(r"\d+/\d+", plan.fps or ""):
            raise ConvertError(f"can't read frame rate ({plan.fps})")
        log("Profile 7: extracting HEVC and converting the RPU to 8.1")
        if progress:
            progress("dovi", None)
        # Streamed: the extracted video never touches the work disk.
        run.pipe([s.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-i", plan.src,
                  "-map", vmap, "-c:v", "copy", "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", "-"],
                 [s.dovi_tool, "-m", "2", "convert", "--discard", "-", "-o", str(job / "p81.hevc")])
        run([s.mkvmerge, "-q", "-o", str(job / "video.mkv"), "--default-duration",
             f"0:{plan.fps}fps", str(job / "p81.hevc")], ok=(0, 1))
        (job / "p81.hevc").unlink()
        video_src, vmap = str(job / "video.mkv"), "0:v:0"

    # 2. Remux to MP4
    args = [s.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-y"]
    if video_src == plan.src:
        args += ["-i", plan.src]
        ain = 0
    else:
        args += ["-i", video_src, "-i", plan.src]
        ain = 1
    chap_in = ain
    if plan.chapters:
        meta = job / "chapters.txt"
        meta.write_text(ffmetadata_chapters(plan.chapters), encoding="utf-8")
        args += ["-f", "ffmetadata", "-i", str(meta)]
        chap_in = ain + 1
    args += ["-map", vmap]
    per_stream: list[str] = []
    for o, a in enumerate(plan.audio):
        args += ["-map", f"{ain}:{a.index}"]
        t = a.out_title
        if t:         # MP4 drops MKV track titles unless written explicitly
            args += [f"-metadata:s:a:{o}", f"title={t}", f"-metadata:s:a:{o}", f"handler_name={t}"]
        args += [f"-disposition:a:{o}", "default" if a.default else "0"]
        if a.transcode:   # must come after "-c copy": the last matching option wins
            per_stream += [f"-c:a:{o}", "eac3", f"-b:a:{o}", a.bitrate, f"-ac:a:{o}", str(a.channels)]
    out = job / "out.mp4"
    args += ["-map_chapters", str(chap_in), "-map_metadata", str(ain),
             "-c", "copy", *per_stream,
             "-tag:v", "hvc1", "-strict", "unofficial", "-movflags", "+faststart", str(out)]
    if progress:
        progress("remux", None)
    log("remuxing to MP4")
    run(args)

    # 3. Subtitles as sidecars
    sidecars: list[tuple[str, str]] = []
    if plan.subs:
        sd = job / "subs"
        sd.mkdir(exist_ok=True)
        if progress:
            progress("subs", None)
        run([s.mkvextract, plan.src, "tracks"] +
            [f"{sp.track_id}:{sd / sp.name}" for sp in plan.subs], ok=(0, 1))
        for sp in plan.subs:
            for f in sp.files:
                sidecars.append((str(sd / f), f))
        log(f"extracted {len(plan.subs)} subtitle track(s)")
    return Built(mp4=str(out), sidecars=sidecars)


def _ffmeta_escape(s: str) -> str:
    return re.sub(r"([=;#\\\n])", r"\\\1", s)


def ffmetadata_chapters(chapters: list[Chapter]) -> str:
    out = [";FFMETADATA1"]
    for c in chapters:
        out += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={round(c.start * 1000)}",
                f"END={round(c.end * 1000)}"]
        if c.title:
            out.append("title=" + _ffmeta_escape(c.title))
    return "\n".join(out) + "\n"


def verify(plan: Plan, built: Built, s: Settings) -> str:
    """Check the MP4 before the original is touched. Returns a one-line summary."""
    try:
        info = probe(built.mp4, s.ffprobe)
    except ProbeError as e:
        raise ConvertError(f"ffprobe can't read the new MP4: {e}") from e
    v = info.video
    if v is None or v.codec != "hevc":
        raise ConvertError("no HEVC video in the MP4")
    if plan.duration is None or info.duration is None:
        raise ConvertError(f"missing duration (in={plan.duration} out={info.duration})")
    if abs(plan.duration - info.duration) > 2:
        raise ConvertError(f"duration mismatch: original {plan.duration:.2f}s, "
                           f"MP4 {info.duration:.2f}s")
    if plan.video_duration and v.duration and abs(plan.video_duration - v.duration) > 2:
        raise ConvertError(f"video length mismatch: original {plan.video_duration:.2f}s, "
                           f"MP4 {v.duration:.2f}s")
    if len(info.audio) != len(plan.audio):
        raise ConvertError(f"audio tracks: expected {len(plan.audio)}, got {len(info.audio)}")
    for i, (want_a, got) in enumerate(zip(plan.audio, info.audio)):
        expect = "eac3" if want_a.transcode else want_a.codec
        if got.codec != expect:
            raise ConvertError(f"audio track {i}: expected {expect}, got {got.codec}")
    want = (8,) if plan.convert_p7 else (5, 8)
    if v.dv_profile not in want:
        raise ConvertError(f"Dolby Vision missing or wrong in MP4 (got {v.dv_profile!r}, "
                           f"want {' or '.join(map(str, want))})")
    if plan.frames and v.frames and plan.frames != v.frames:
        raise ConvertError(f"video frames: original {plan.frames}, MP4 {v.frames}")
    got = [(round(c.start, 1), c.title) for c in info.chapters]
    want = [(round(c.start, 1), c.title) for c in plan.chapters]
    if len(got) != len(want) or any(abs(g[0] - w[0]) > 0.2 or g[1] != w[1]
                                    for g, w in zip(got, want)):
        raise ConvertError(f"chapters differ: expected {want[:4]}, got {got[:4]}")
    for local, name in built.sidecars:
        if not os.path.isfile(local) or os.path.getsize(local) == 0:
            raise ConvertError(f"subtitle sidecar missing or empty: {name}")
    return (f"verified: {info.duration:.2f}s, {len(info.audio)} audio track(s), "
            f"DV profile {v.dv_profile}, {v.frames or '?'} frames, {len(info.chapters)} chapter(s), "
            f"{len(built.sidecars)} sidecar(s)")


def free_bytes(path: str) -> int:
    p = path
    while p and not os.path.exists(p):
        p = os.path.dirname(p)
    return shutil.disk_usage(p or "/").free
