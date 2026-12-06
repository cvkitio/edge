from cvkit_detect.clips import ClipConfig, ClipRecorder
from cvkit_detect.debuglog import DebugLog


def frames(rec, t0, t1, fps=10, gop=10):
    i = 0
    t = t0
    while t < t1:
        rec.feed(t, b"x" * 10, i % gop == 0)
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
