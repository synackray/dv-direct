import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

HERE = Path(__file__).parent
TOOLS = ["ffmpeg", "ffprobe", "x265", "mkvmerge", "mkvextract", "dovi_tool"]


@pytest.fixture(scope="session")
def samples(tmp_path_factory):
    missing = [t for t in TOOLS if not shutil.which(t)]
    if missing:
        pytest.skip(f"missing tools: {', '.join(missing)}")
    out = tmp_path_factory.mktemp("samples")
    subprocess.run(["bash", str(HERE / "fixtures" / "make_samples.sh"), str(out)], check=True,
                   capture_output=True)
    return out


class FakeServer:
    """Pretends to be Jellyfin, Radarr and Sonarr on one port."""

    def __init__(self):
        self.playing: list[str] = []      # paths reported as playing
        self.posts: list[tuple[str, dict]] = []
        self.movies: list[dict] = []
        self.fail_sessions = False
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, obj, code=200):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/Sessions":
                    if fake.fail_sessions:
                        return self._send({"error": "down"}, 500)
                    return self._send([{"UserName": "viewer", "Client": "TV",
                                        "NowPlayingItem": {"Path": p, "Name": "x"},
                                        "PlayState": {"IsPaused": True}} for p in fake.playing]
                                      + [{"UserName": "idle"}])
                if self.path == "/System/Info":
                    return self._send({"Version": "10.11.0", "ServerName": "test"})
                if self.path == "/api/v3/movie":
                    return self._send(fake.movies)
                if self.path == "/api/v3/series":
                    return self._send([])
                if self.path == "/api/v3/system/status":
                    return self._send({"appName": "Radarr", "version": "6"})
                self._send({}, 404)

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n) or b"{}")
                fake.posts.append((self.path, body))
                self._send({})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


@pytest.fixture
def fake():
    f = FakeServer()
    yield f
    f.close()


@pytest.fixture
def env(tmp_path, monkeypatch, fake):
    """A media share with a movies library, a data folder and settings pointing at the fake."""
    from dvdirect import scan as scanmod
    from dvdirect import settings as st

    media = tmp_path / "media"
    (media / "movies").mkdir(parents=True)
    (media / "shows").mkdir()
    data = tmp_path / "data"
    monkeypatch.setattr(st, "DATA_DIR", data)
    monkeypatch.setattr(scanmod, "MIN_SIZE", 0)
    for k in list(os.environ):
        if k.startswith("DV_DIRECT_"):
            monkeypatch.delenv(k)
    con = st.open_db()
    s = st.save(con, media_root=str(media),
                library_paths=f"{media}/movies,{media}/shows",
                archive_path=str(media / "_originals"), jellyfin_url=fake.url,
                jellyfin_key="k", radarr_url=fake.url, radarr_key="k",
                min_free_gb_nas=0, check_hdr10plus=True)

    class Env:
        pass
    e = Env()
    e.con, e.s, e.media, e.data, e.fake = con, s, media, data, fake

    def add(sample, samples_dir, title="Film (2020)", name=None):
        d = media / "movies" / title
        d.mkdir(exist_ok=True)
        dst = d / (name or f"{title}.{sample.split('.')[-1]}")
        shutil.copyfile(samples_dir / sample, dst)
        fake.movies.append({"id": len(fake.movies) + 1, "path": str(d)})
        return str(dst)
    e.add = add
    yield e
    con.close()
