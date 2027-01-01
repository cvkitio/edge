import json
import os

import pytest

from cvkit_detect import clips as clips_mod
from cvkit_detect.clips import ClipConfig, ClipRecorder
from cvkit_detect.debuglog import DebugLog


def frames(rec, t0, t1, fps=10, gop=10, rendition="sub"):
    i = 0
    t = t0
    while t < t1:
        rec.feed(t, b"x" * 10, i % gop == 0, rendition)
        i += 1
        t = round(t + 1 / fps, 3)


def test_ring_keeps_pre_seconds_from_a_keyframe(tmp_path):
    rec = ClipRecorder(ClipConfig(dir=str(tmp_path), pre_s=3), "s", "c", "h264")
    frames(rec, 0, 20)
    assert rec.ring[0][2]                          # starts at a keyframe
    span = rec.ring[-1][0] - rec.ring[0][0]
    assert 3 <= span <= 4.1                        # at least pre_s, at most pre_s + one GOP


def test_clip_spans_before_and_after_and_merges_events(tmp_path, monkeypatch):
    done = []
    rec = ClipRecorder(ClipConfig(dir=str(tmp_path), pre_s=3, post_s=2), "s", "c", "h264")
    monkeypatch.setattr(rec, "_finish", lambda: done.append(rec.clip) or setattr(rec, "clip", None))
    frames(rec, 0, 10)
    rec.event_start("e1", 10.0)
    frames(rec, 10, 11)
    rec.event_start("e2", 11.0)                    # second event joins the same clip
    frames(rec, 11, 12)
    rec.event_end("e2", 12.0)
    frames(rec, 12, 20)
    (clip,) = done
    assert clip.events == ["e1", "e2"]
    assert clip.frames[0][0] <= 7.0 and clip.frames[0][2]   # >= pre_s before the start, from a keyframe
    assert 13.9 <= clip.frames[-1][0] <= 14.1                # post_s after the last end


def test_debuglog_summarises_frames_per_second():
    d = DebugLog()
    d.frame(100.1, [(1, "person", 0.8), (2, "car", 0.3)], 0.5)
    d.frame(100.5, [(1, "person", 0.9)], 0.5)
    d.add(101.2, "gate", action="close")
    e = d.since(0)
    assert e[0] == {"t": 100.0, "kind": "frames", "n": 2, "best": {"person": 0.9}, "tracks": [1], "low": {"car": 0.3}}
    assert e[1]["kind"] == "gate"


def test_both_renditions_buffer_side_by_side_from_their_own_keyframes(tmp_path, monkeypatch):
    done = []
    rec = ClipRecorder(ClipConfig(dir=str(tmp_path), pre_s=3, post_s=2), "s", "c", {"sub": "h264", "main": "h265"})
    monkeypatch.setattr(rec, "_finish", lambda: done.append(rec.clip) or setattr(rec, "clip", None))
    for k in range(100):                         # interleaved, main's keyframes 0.5 s after sub's
        t = round(k * 0.1, 3)
        rec.feed(t, b"s", k % 10 == 0, "sub")
        rec.feed(t + 0.05, b"m" * 4, k % 10 == 5, "main")
    rec.event_start("e1", 10.0)
    for k in range(100, 130):
        t = round(k * 0.1, 3)
        rec.feed(t, b"s", k % 10 == 0, "sub")
        rec.feed(t + 0.05, b"m" * 4, k % 10 == 5, "main")
    (clip,) = done
    sub, main = clip.renditions["sub"], clip.renditions["main"]
    assert sub[0][2] and main[0][2] and sub[0][1] == b"s" and main[0][1] == b"mmmm"
    assert clip.started == min(sub[0][0], main[0][0])
    assert sub[0][0] <= 7.0 and main[0][0] <= 7.05
    rec.feed(20.0, b"z", True, "other")          # a rendition it wasn't made for: ignored
    assert set(rec.rings) == {"sub", "main"}


def test_pick_renditions():
    full = [(t / 10, b"", t % 10 == 0) for t in range(100)]
    short = full[:30]
    late = full[5:]                               # doesn't start at a keyframe
    assert set(clips_mod.pick({"sub": full, "main": full}, "auto")) == {"sub", "main"}
    assert set(clips_mod.pick({"sub": full, "main": full}, "both")) == {"sub", "main"}
    assert set(clips_mod.pick({"sub": full, "main": full}, "sub")) == {"sub"}
    assert set(clips_mod.pick({"sub": full, "main": full}, "main")) == {"main"}
    assert set(clips_mod.pick({"sub": full, "main": short}, "both")) == {"sub"}   # main failed mid-clip
    assert set(clips_mod.pick({"sub": full, "main": short}, "main")) == {"sub"}   # falls back to the sub-stream
    assert set(clips_mod.pick({"sub": full, "main": late}, "both")) == {"sub"}
    assert clips_mod.pick({"sub": [], "main": []}, "both") == {}
    with pytest.raises(ValueError):
        ClipConfig(renditions="everything")


def test_written_clip_has_mp4_hls_and_json(tmp_path, monkeypatch):
    """The writer thread end to end, GStreamer's mp4mux replaced (it isn't on every test box)."""
    import threading
    from cvkit_detect import hls
    monkeypatch.setattr(clips_mod, "mux_mp4", lambda path, fr, codec: open(path, "wb").write(b"mp4" * len(fr)))
    calls = []

    def fake_hls(d, rend, seg):
        calls.append((d, {r: (len(fr), c) for r, (fr, c) in rend.items()}, seg))
        os.makedirs(d)
        return {"origin": 1.0, "segment_s": seg, "renditions": [
            {"name": r, "init_bytes": 10, "segments": [{"name": "seg00000.m4s", "bytes": 5}]} for r in rend]}
    monkeypatch.setattr(hls, "write_clip_hls", fake_hls)
    got = threading.Event()
    rec = ClipRecorder(ClipConfig(dir=str(tmp_path), pre_s=2, post_s=1), "s", "c", {"sub": "h264", "main": "h265"},
                       on_done=lambda m: got.set())
    frames(rec, 0, 5)
    frames(rec, 0, 5, rendition="main")
    rec.event_start("abcdef1234", 5.0)
    rec.flush()
    assert got.wait(5)
    (meta,) = clips_mod.list_clips(str(tmp_path), "s", "c")
    assert meta["source"] == "main" and meta["file"].endswith(".mp4") and meta["bytes"] > 0
    assert meta["hls"]["dir"] == meta["file"][:-4] + ".hls" and meta["hls_bytes"] == 30
    assert calls[0][1] == {"sub": (30, "h264"), "main": (30, "h265")}
    assert os.path.isdir(os.path.join(tmp_path, meta["hls"]["dir"]))


def test_prune_counts_and_deletes_hls_folders(tmp_path):
    d = tmp_path / "s" / "c"
    d.mkdir(parents=True)
    for i, name in enumerate(["a", "b", "c"]):
        (d / f"{name}.mp4").write_bytes(b"x" * 300_000)
        (d / f"{name}.json").write_text("{}")
        (d / f"{name}.hls" / "sub").mkdir(parents=True)
        (d / f"{name}.hls" / "sub" / "seg00000.m4s").write_bytes(b"x" * 300_000)
        for p in (d / f"{name}.mp4", d / f"{name}.json", d / f"{name}.hls"):
            os.utime(p, (1000 + i, 1000 + i))
    clips_mod.prune(str(tmp_path), 0.7)          # 3 clips x 0.6 MB: the oldest two go
    assert sorted(os.listdir(d)) == ["c.hls", "c.json", "c.mp4"]


def test_resolve_clip_file_serves_only_this_cameras_clip_files(tmp_path):
    d = tmp_path / "s" / "c"
    (d / "x.hls" / "sub").mkdir(parents=True)
    (tmp_path / "s" / "other").mkdir()
    for p in ("x.mp4", "x.json", "x.hls/master.m3u8", "x.hls/sub/init.mp4", "x.hls/sub/seg00000.m4s",
              "x.hls/sub/index.m3u8", "x.hls/sub/notes.txt"):
        (d / p).write_bytes(b"1")
    (tmp_path / "s" / "other" / "y.mp4").write_bytes(b"1")
    (tmp_path / "secret.mp4").write_bytes(b"1")
    os.symlink(tmp_path / "secret.mp4", d / "link.mp4")
    r = str(tmp_path)

    def ok(rel):
        return clips_mod.resolve_clip_file(r, "s", "c", rel) is not None
    for good in ("s/c/x.mp4", "s/c/x.hls/master.m3u8", "s/c/x.hls/sub/init.mp4", "s/c/x.hls/sub/seg00000.m4s",
                 "s/c/x.hls/sub/index.m3u8", "s/c/./x.mp4"):
        assert ok(good), good
    for bad in ("s/c/x.json", "s/c/x.hls/sub/notes.txt", "s/other/y.mp4", "secret.mp4", "s/c/../../secret.mp4",
                "s/c/link.mp4", "/etc/passwd", "s/c/x.hls/sub", "s/c/missing.mp4", "", "s/c/x.mp4\x00",
                "s/c/../other/y.mp4"):
        assert not ok(bad), bad
    assert clips_mod.resolve_clip_file(r, "s", "c", 5) is None
