"""Settings, stored in the SQLite settings table so the CLI and the web UI share them.

The data folder comes from $DV_DIRECT_DATA (default /var/lib/dv-direct). Every key
can be overridden for one process with an environment variable named
DV_DIRECT_<KEY> (upper case), which the tests use.
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from . import db

DATA_DIR = Path(os.environ.get("DV_DIRECT_DATA", "/var/lib/dv-direct"))

SECRET_KEYS = {"radarr_key", "sonarr_key", "jellyfin_key", "admin_password_hash",
               "session_secret", "notify_url"}


@dataclass
class Settings:
    media_root: str = "/mnt/media"
    library_paths: list[str] = field(default_factory=lambda: [
        "/mnt/media/movies", "/mnt/media/shows", "/mnt/media/music-videos"])
    archive_path: str = "/mnt/media/_originals"
    retention_days: int = 30
    work_dir: str = ""                      # default: <data>/work (local disk)
    window_start: str = "02:00"             # nightly run starts
    window_stop: str = "04:00"              # no new file is started after this
    cleanup_time: str = "04:30"             # expired archive folders are deleted
    nightly_enabled: bool = False           # off until the owner turns it on
    profile: str = "lg-webos23"
    require_jellyfin: bool = True           # refuse to swap if Jellyfin can't be asked
    radarr_url: str = ""
    radarr_key: str = ""
    sonarr_url: str = ""
    sonarr_key: str = ""
    jellyfin_url: str = ""
    jellyfin_key: str = ""
    notify_url: str = ""                    # Apprise URL(s), optional
    notify_on: str = "failures"             # failures | runs | never
    check_hdr10plus: bool = True
    # Audio MP4 can't hold (TrueHD, PCM, ...): "eac3" converts it, "drop" leaves it out.
    audio_transcode: str = "eac3"
    # Subtitle languages to extract, e.g. "eng,ita". Empty = all. Forced tracks and
    # tracks with no language are always kept.
    subtitle_languages: str = ""
    min_free_gb_nas: int = 20               # keep this much free on the share after a swap
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    mkvmerge: str = "mkvmerge"
    mkvextract: str = "mkvextract"
    dovi_tool: str = "dovi_tool"
    admin_user: str = "admin"
    admin_password_hash: str = ""
    session_secret: str = ""

    @property
    def data_dir(self) -> Path:
        return DATA_DIR

    @property
    def work(self) -> Path:
        return Path(self.work_dir) if self.work_dir else DATA_DIR / "work"

    @property
    def logs(self) -> Path:
        return DATA_DIR / "logs"

    def public(self) -> dict:
        d = asdict(self)
        for k in SECRET_KEYS:
            if d.get(k):
                d[k] = "********"
        return d


def _coerce(f, raw):
    t = f.type if isinstance(f.type, str) else getattr(f.type, "__name__", str(f.type))
    if "list" in t:
        if isinstance(raw, str):
            raw = [p.strip() for p in raw.replace("\n", ",").split(",") if p.strip()]
        return list(raw)
    if t == "bool":
        if isinstance(raw, str):
            return raw.strip().lower() in ("1", "true", "yes", "on")
        return bool(raw)
    if t == "int":
        return int(raw)
    return str(raw)


def load(con) -> Settings:
    s = Settings()
    stored = {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM settings")}
    for f in fields(Settings):
        if f.name in stored:
            setattr(s, f.name, _coerce(f, json.loads(stored[f.name])))
        env = os.environ.get("DV_DIRECT_" + f.name.upper())
        if env is not None:
            setattr(s, f.name, _coerce(f, env))
    return s


def save(con, **changes) -> Settings:
    known = {f.name: f for f in fields(Settings)}
    for k, v in changes.items():
        if k not in known:
            raise KeyError(f"unknown setting: {k}")
        v = _coerce(known[k], v)
        con.execute("INSERT INTO settings(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, json.dumps(v)))
    return load(con)


def open_db():
    return db.connect(DATA_DIR / "dv-direct.db")
