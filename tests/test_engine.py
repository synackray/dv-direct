import datetime as dt
import json
import os

import pytest

from dvdirect import db, swap as swapmod
from dvdirect.convert import ConvertError, Skip, make_plan
from dvdirect.probe import probe
from dvdirect.runner import (CONVERTED, DEFERRED, DRY_RUN, FAILED, convert_one, in_window,
                             queue, run)
from dvdirect.scan import scan
from dvdirect.settings import save


def actions(con):
    return {os.path.basename(r["path"]): r["action"] for r in con.execute("SELECT * FROM files")}


def test_scan_classifies(env, samples):
    for name in ["p8.mkv", "p5.mkv", "p7.mkv", "hdr10.mkv", "truehd.mkv", "h264.mp4"]:
        env.add(name, samples, title=name.split(".")[0], name=name)
    st = scan(env.con, env.s)
    assert st.probed == 6
    assert actions(env.con) == {"p8.mkv": "remux", "p5.mkv": "remux", "p7.mkv": "convert_p7",
                                "hdr10.mkv": "ok", "truehd.mkv": "remux", "h264.mp4": "ok"}
    flags = json.loads(env.con.execute("SELECT flags FROM files WHERE path LIKE '%truehd.mkv'")
                       .fetchone()[0])
    assert "AUDIO_TRANSCODE" in flags
    # With audio_transcode=drop, a film whose only audio is TrueHD is report-only.
    s = save(env.con, audio_transcode="drop")
    scan(env.con, s, full=True)
    assert actions(env.con)["truehd.mkv"] == "report"
    save(env.con, audio_transcode="eac3")
    scan(env.con, env.s, full=True)
    # Second scan is served from the cache.
    assert scan(env.con, env.s).probed == 0
    assert [os.path.basename(r["path"]) for r in queue(env.con)] == [
        "p5.mkv", "p7.mkv", "p8.mkv", "truehd.mkv"]


def test_plan_p8(env, samples):
    src = env.add("p8.mkv", samples)
    p = make_plan(src, env.s, today=dt.date(2026, 12, 15))
    assert p.final == src[:-4] + ".mp4"
    assert p.archive_path == f"{env.media}/_originals/2026-12-15/movies/Film (2020)/Film (2020).mkv"
    assert [(a.codec, a.out_title, a.default, a.transcode) for a in p.audio] == [
        ("ac3", "Surround 5.1", True, False), ("truehd", "TrueHD Atmos [E-AC3]", False, True),
        ("dts", "DTS", False, False), ("flac", "Italiano FLAC", False, False),
        ("aac", "Commentary", False, False)]
    assert p.audio_dropped == []
    assert [sp.name for sp in p.subs] == [
        "Film (2020).eng.srt", "Film (2020).eng.sdh.srt", "Film (2020).fre.forced.srt",
        "Film (2020).eng.ass"]
    assert not p.convert_p7 and p.dv_profile == 8 and p.frames == 48


def test_plan_skips_and_errors(env, samples):
    with pytest.raises(Skip, match="no Dolby Vision"):
        make_plan(env.add("hdr10.mkv", samples, title="A"), env.s)
    with pytest.raises(Skip, match="not an MKV"):
        make_plan(env.add("h264.mp4", samples, title="B"), env.s)
    s = save(env.con, audio_transcode="drop")
    with pytest.raises(ConvertError, match="no MP4-compatible audio"):
        make_plan(env.add("truehd.mkv", samples, title="C"), s)
    env.s = save(env.con, audio_transcode="eac3")
    src = env.add("p8.mkv", samples, title="D")
    open(src[:-4] + ".mp4", "w").close()
    with pytest.raises(ConvertError, match="target already exists"):
        make_plan(src, env.s)


def test_convert_p8_end_to_end(env, samples):
    src = env.add("p8.mkv", samples)
    scan(env.con, env.s)
    r = convert_one(env.con, src, env.s)
    assert r.result == CONVERTED, r.message
    mp4 = src[:-4] + ".mp4"
    d = os.path.dirname(src)
    assert not os.path.exists(src)
    assert sorted(os.listdir(d)) == sorted([
        "Film (2020).mp4", "Film (2020).eng.srt", "Film (2020).eng.sdh.srt",
        "Film (2020).fre.forced.srt", "Film (2020).eng.ass"])
    day = dt.date.today().isoformat()
    arch = env.media / "_originals" / day / "movies" / "Film (2020)" / "Film (2020).mkv"
    assert arch.is_file()
    info = probe(mp4)
    assert info.video.dv_profile == 8 and info.video.frames == 48
    assert [(a.codec, a.title, a.default) for a in info.audio] == [
        ("ac3", "Surround 5.1", True), ("eac3", "TrueHD Atmos [E-AC3]", False),
        ("dts", "DTS", False), ("flac", "Italiano FLAC", False), ("aac", "Commentary", False)]
    assert [(round(c.start, 1), c.title) for c in info.chapters] == [
        (0.0, "Opening"), (1.0, "Middle")]
    assert "Hello" in open(os.path.join(d, "Film (2020).eng.srt")).read()
    manifest = (env.media / "_originals" / "manifest.tsv").read_text().splitlines()
    assert len(manifest) == 1 and manifest[0].split("\t")[1:4] == [src, mp4, str(arch)]
    paths = [p for p, _ in env.fake.posts]
    assert "/Library/Media/Updated" in paths and "/api/v3/command" in paths
    cmd = next(b for p, b in env.fake.posts if p == "/api/v3/command")
    assert cmd == {"name": "RescanMovie", "movieId": 1}
    # Library cache follows the swap; the queue is empty.
    assert actions(env.con) == {"Film (2020).mp4": "ok"}
    assert queue(env.con) == []
    assert not any(os.scandir(env.s.work))      # work files cleaned up


def test_convert_p7(env, samples):
    src = env.add("p7.mkv", samples)
    r = convert_one(env.con, src, env.s)
    assert r.result == CONVERTED, r.message
    info = probe(src[:-4] + ".mp4")
    assert info.video.dv_profile == 8
    assert [(a.codec, a.title, a.default, a.channels) for a in info.audio] == [
        ("eac3", "TrueHD 7.1 [E-AC3]", True, 2), ("ac3", "AC3 5.1", False, 6)]
    assert "8.1" in "\n".join(r.plan_lines)


def test_convert_p5(env, samples):
    src = env.add("p5.mkv", samples)
    r = convert_one(env.con, src, env.s)
    assert r.result == CONVERTED, r.message
    info = probe(src[:-4] + ".mp4")
    assert info.video.dv_profile == 5
    # The lone "Credits" chapter keeps its time; "Chapter 1" fills 0 to 1.5 s.
    assert [(round(c.start, 1), c.title) for c in info.chapters] == [(0.0, "Chapter 1"), (1.5, "Credits")]


def test_deferred_when_playing(env, samples):
    src = env.add("p8.mkv", samples)
    env.fake.playing = [src]
    r = convert_one(env.con, src, env.s)
    assert r.result == DEFERRED
    assert os.path.isfile(src) and not os.path.exists(src[:-4] + ".mp4")
    assert env.con.execute("SELECT count(*) FROM swaps").fetchone()[0] == 0


def test_deferred_without_jellyfin(env, samples):
    src = env.add("p8.mkv", samples)
    s = save(env.con, jellyfin_url="")
    assert convert_one(env.con, src, s).result == DEFERRED
    env.fake.fail_sessions = True
    s = save(env.con, jellyfin_url=env.fake.url)
    assert convert_one(env.con, src, s).result == DEFERRED
    assert os.path.isfile(src)


def test_dry_run_changes_nothing(env, samples):
    src = env.add("p8.mkv", samples)
    before = sorted(os.listdir(os.path.dirname(src)))
    sm = run(env.con, env.s, dry_run=True)
    assert [j.result for j in sm.jobs] == [DRY_RUN]
    assert sorted(os.listdir(os.path.dirname(src))) == before
    assert not (env.media / "_originals").exists()


def test_restore(env, samples):
    src = env.add("p8.mkv", samples)
    r = convert_one(env.con, src, env.s)
    swapmod.restore(env.con, r.swap_id, env.s)
    assert os.listdir(os.path.dirname(src)) == ["Film (2020).mkv"]
    row = env.con.execute("SELECT excluded FROM files WHERE path=?", (src,)).fetchone()
    assert row["excluded"] == 1
    scan(env.con, env.s)
    assert queue(env.con) == []       # restored file isn't converted again
    st = env.con.execute("SELECT state FROM swaps WHERE id=?", (r.swap_id,)).fetchone()[0]
    assert st == "restored"


def test_swap_failure_rolls_back(env, samples, monkeypatch):
    src = env.add("p8.mkv", samples)
    real = os.rename

    def flaky(a, b):
        if str(a).endswith(".mp4.partial"):
            raise OSError("simulated NAS hiccup")
        return real(a, b)
    monkeypatch.setattr(swapmod.os, "rename", flaky)
    r = convert_one(env.con, src, env.s)
    assert r.result == FAILED and "rolled back" in r.message
    assert os.listdir(os.path.dirname(src)) == ["Film (2020).mkv"]
    assert env.con.execute("SELECT state FROM swaps").fetchone()[0] == "rolled_back"
    # Failed files wait until they change.
    assert queue(env.con) == []
    os.utime(src, (1, 1))
    scan(env.con, env.s)
    assert len(queue(env.con)) == 1


def test_recover_interrupted_swap(env, samples, monkeypatch):
    src = env.add("p8.mkv", samples)
    real = os.rename

    def crash(a, b):
        if str(a).endswith(".mp4.partial"):
            raise KeyboardInterrupt("power cut")
        return real(a, b)
    monkeypatch.setattr(swapmod.os, "rename", crash)
    monkeypatch.setattr(swapmod, "rollback", lambda *a, **k: None)
    with pytest.raises(KeyboardInterrupt):
        convert_one(env.con, src, env.s)
    assert not os.path.exists(src)                       # original is in the archive
    monkeypatch.undo()
    assert swapmod.recover(env.con) == 1
    assert os.listdir(os.path.dirname(src)) == ["Film (2020).mkv"]


def test_cleanup(env):
    a = env.media / "_originals"
    for d in ["2026-10-01", "2026-11-14", "2026-11-20", "keep-me"]:
        (a / d / "movies").mkdir(parents=True)
        (a / d / "movies" / "x.mkv").write_text("x")
    gone = swapmod.cleanup(env.con, env.s, dry_run=True, today=dt.date(2026, 12, 15))
    assert len(gone) == 2 and (a / "2026-10-01").exists()
    swapmod.cleanup(env.con, env.s, today=dt.date(2026, 12, 15))
    assert sorted(os.listdir(a)) == ["2026-11-20", "keep-me"]


def test_window():
    t = lambda h, m: dt.datetime(2026, 12, 15, h, m)
    assert in_window(t(2, 0), "02:00", "04:00")
    assert in_window(t(3, 59), "02:00", "04:00")
    assert not in_window(t(4, 0), "02:00", "04:00")
    assert not in_window(t(14, 0), "02:00", "04:00")
    assert in_window(t(23, 30), "23:00", "04:00") and in_window(t(1, 0), "23:00", "04:00")


def test_run_respects_window_and_watchers(env, samples):
    env.add("p8.mkv", samples)
    sm = run(env.con, env.s, clock=lambda: dt.datetime(2026, 12, 15, 4, 30))
    assert sm.converted == 0 and "past 04:00" in sm.stop_reason
    env.fake.playing = ["/mnt/media/movies/Something else.mkv"]
    sm = run(env.con, env.s, clock=lambda: dt.datetime(2026, 12, 15, 2, 30))
    assert sm.converted == 0 and "watching" in sm.stop_reason
    env.fake.playing = []
    sm = run(env.con, env.s, clock=lambda: dt.datetime(2026, 12, 15, 2, 30))
    assert sm.converted == 1 and sm.remaining == 0


def test_verify_catches_bad_output(env, samples, monkeypatch):
    from dvdirect import convert
    src = env.add("p8.mkv", samples)
    real_build = convert.build

    def short_build(plan, s, job_dir, log, progress=None):
        b = real_build(plan, s, job_dir, log, progress)
        os.replace(b.mp4, b.mp4 + ".x")
        import subprocess
        subprocess.run(["ffmpeg", "-v", "error", "-i", b.mp4 + ".x", "-map", "0", "-c", "copy",
                        "-t", "0.5", "-tag:v", "hvc1", "-strict", "unofficial", b.mp4], check=True)
        return b
    monkeypatch.setattr("dvdirect.runner.build", short_build)
    r = convert_one(env.con, src, env.s)
    assert r.result == FAILED and ("mismatch" in r.message or "frames" in r.message)
    assert os.path.isfile(src) and not os.path.exists(src[:-4] + ".mp4")


def test_scheduler(env, samples, monkeypatch):
    from dvdirect import daemon
    env.add("p8.mkv", samples)
    clock = {"t": dt.datetime(2026, 12, 15, 1, 59)}
    sch = daemon.Scheduler(clock=lambda: clock["t"])
    sch.startup()
    sch.tick()                                      # nightly disabled, before window
    save(env.con, nightly_enabled=True)
    sch.tick()
    assert env.con.execute("SELECT count(*) FROM runs").fetchone()[0] == 0
    clock["t"] = dt.datetime(2026, 12, 15, 2, 0, 30)
    sch.tick()
    assert env.con.execute("SELECT converted FROM runs").fetchone()[0] == 1
    sch.tick()                                      # same night: no second run
    assert env.con.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
    assert daemon.night_of(dt.datetime(2026, 12, 16, 1, 0), "23:00") == "2026-12-15"


def test_space_shortage_defers_and_dry_run_records_nothing(env, samples, monkeypatch):
    src = env.add("p8.mkv", samples)
    monkeypatch.setattr("dvdirect.runner.free_bytes", lambda p: 0)
    sm = run(env.con, env.s, dry_run=True)
    assert [j.result for j in sm.jobs] == [DEFERRED]
    r = convert_one(env.con, src, env.s)
    assert r.result == DEFERRED and "work disk" in r.message
    assert len(queue(env.con)) == 1          # still queued


def test_truehd_only_film_keeps_its_audio(env, samples):
    src = env.add("truehd.mkv", samples)
    r = convert_one(env.con, src, env.s)
    assert r.result == CONVERTED, r.message
    assert [(a.codec, a.title) for a in probe(src[:-4] + ".mp4").audio] == [
        ("eac3", "TrueHD 2.0 [E-AC3]")]


def test_subtitle_languages(env, samples):
    src = env.add("p8.mkv", samples)
    s = save(env.con, subtitle_languages="ita")
    p = make_plan(src, s)
    # English tracks are left out; the forced French track is always kept.
    assert [sp.name for sp in p.subs] == ["Film (2020).fre.forced.srt"]
    assert p.subs_filtered == 3
    s = save(env.con, subtitle_languages="en, it")      # 2-letter codes work too
    assert len(make_plan(src, s).subs) == 4


def test_pipe_reports_either_side_failing():
    from dvdirect.convert import Runner
    run = Runner(lambda m: None)
    run.pipe(["printf", "abc"], ["cat"])
    with pytest.raises(ConvertError, match="false exited 1"):
        run.pipe(["printf", "abc"], ["false"])
    with pytest.raises(ConvertError, match="sh exited 3"):
        run.pipe(["sh", "-c", "echo boom >&2; exit 3"], ["cat"])


def test_subtitle_past_the_end_doesnt_fail_verify(env, samples):
    from dvdirect.probe import probe as pr
    assert pr(str(samples / "longsub.mkv")).duration > 5      # the MKV is ~6 s long
    src = env.add("longsub.mkv", samples)
    r = convert_one(env.con, src, env.s)
    assert r.result == CONVERTED, r.message
    assert pr(src[:-4] + ".mp4").duration < 3                 # the MP4 is the 2 s film
