"""Jellyfin, Radarr and Sonarr over their HTTP APIs (stdlib only)."""
from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request

log = logging.getLogger("dvdirect.integrations")


class ApiError(RuntimeError):
    pass


def _call(method: str, url: str, headers: dict, body=None, timeout: int = 20):
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers = {**headers, "Content-Type": "application/json"}
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise ApiError(f"{method} {url}: HTTP {e.code}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ApiError(f"{method} {url}: {getattr(e, 'reason', e)}") from e
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode(errors="replace")


class Jellyfin:
    def __init__(self, url: str, key: str):
        self.url, self.key = url.rstrip("/"), key

    @property
    def configured(self) -> bool:
        return bool(self.url and self.key)

    def _h(self):
        return {"Authorization": f'MediaBrowser Token="{self.key}"', "X-Emby-Token": self.key}

    def sessions(self) -> list[dict]:
        return _call("GET", f"{self.url}/Sessions", self._h(), timeout=15) or []

    def now_playing(self) -> list[dict]:
        """[{user, client, path, title, paused}] for every session that is playing something."""
        out = []
        for s in self.sessions():
            item = s.get("NowPlayingItem")
            if item:
                out.append({"user": s.get("UserName", ""), "client": s.get("Client", ""),
                            "device": s.get("DeviceName", ""), "path": item.get("Path", ""),
                            "title": item.get("Name", ""),
                            "paused": bool((s.get("PlayState") or {}).get("IsPaused"))})
        return out

    def is_playing(self, *paths: str) -> bool:
        want = set(paths)
        return any(p["path"] in want for p in self.now_playing())

    def media_updated(self, deleted: list[str] = (), created: list[str] = ()):
        ups = [{"Path": p, "UpdateType": "Deleted"} for p in deleted] + \
              [{"Path": p, "UpdateType": "Created"} for p in created]
        _call("POST", f"{self.url}/Library/Media/Updated", self._h(), {"Updates": ups})

    def test(self) -> str:
        info = _call("GET", f"{self.url}/System/Info", self._h())
        return f"Jellyfin {info.get('Version', '?')} ({info.get('ServerName', '')})"


class Arr:
    """Radarr (kind='movie') or Sonarr (kind='series')."""

    def __init__(self, url: str, key: str, kind: str):
        self.url, self.key, self.kind = url.rstrip("/"), key, kind

    @property
    def configured(self) -> bool:
        return bool(self.url and self.key)

    def _h(self):
        return {"X-Api-Key": self.key}

    def find_id(self, folder: str) -> int | None:
        items = _call("GET", f"{self.url}/api/v3/{self.kind}", self._h(), timeout=60) or []
        folder = folder.rstrip("/")
        best = None
        for it in items:
            p = (it.get("path") or "").rstrip("/")
            if p and (folder == p or folder.startswith(p + "/")):
                if best is None or len(p) > len(best[0]):
                    best = (p, it["id"])
        return best[1] if best else None

    def rescan(self, folder: str) -> int | None:
        iid = self.find_id(folder)
        if iid is None:
            return None
        cmd = "RescanMovie" if self.kind == "movie" else "RescanSeries"
        _call("POST", f"{self.url}/api/v3/command", self._h(),
              {"name": cmd, f"{self.kind}Id": iid})
        return iid

    def test(self) -> str:
        st = _call("GET", f"{self.url}/api/v3/system/status", self._h())
        return f"{st.get('appName', self.kind)} {st.get('version', '?')}"


def notify_library(s, removed: list[str], added: list[str], log_fn=None) -> None:
    """Tell Radarr/Sonarr and Jellyfin that files changed. Never raises."""
    say = log_fn or log.info
    folder = os.path.dirname((added or removed)[0])
    for arr in (Arr(s.radarr_url, s.radarr_key, "movie"), Arr(s.sonarr_url, s.sonarr_key, "series")):
        if not arr.configured:
            continue
        try:
            iid = arr.rescan(folder)
            if iid is not None:
                say(f"{arr.kind} rescan sent (id {iid})")
        except ApiError as e:
            say(f"WARN: {arr.kind} rescan failed: {e}")
    jf = Jellyfin(s.jellyfin_url, s.jellyfin_key)
    if jf.configured:
        try:
            jf.media_updated(removed, added)
            say("Jellyfin notified")
        except ApiError as e:
            say(f"WARN: Jellyfin notify failed: {e}")
