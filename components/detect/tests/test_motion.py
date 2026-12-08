"""Tier 0 gate, using the real emd inspector compiled from components/emd."""

import random
import shutil
import subprocess
from pathlib import Path

import pytest

from cvkit_detect.motion import GateConfig, Inspector, MotionGate, load_library

HERE = Path(__file__).resolve().parents[1]
# In the repo: components/emd. On an edge box: the copy deploy/sync.sh puts in native/.
EMD = next((d for d in (HERE.parent / "emd", HERE / "native") if (d / "include").exists()), HERE.parent / "emd")


@pytest.fixture(scope="session")
def lib(tmp_path_factory):
    src = next((p for p in (EMD / "src" / "emd_inspector.c", EMD / "emd_inspector.c") if p.exists()),
               EMD / "src" / "emd_inspector.c")
    compiler = shutil.which("gcc") or shutil.which("clang")
    if not src.exists() or not compiler:
        pytest.skip("needs components/emd and a C compiler")
    so = tmp_path_factory.mktemp("lib") / "libemd_inspector.so"
    subprocess.run([compiler, "-O2", "-shared", "-fPIC", "-I", str(EMD / "include"), str(src), "-lm", "-o", str(so)],
                   check=True)
    return load_library(str(so))


def stream(gate, t0, seconds, size, fps=10, gop=10, jitter=10, rng=random.Random(1)):
    """Feed a synthetic Axis-like stream: big keyframe every gop, tiny P-frames."""
    out = []
    for i in range(int(seconds * fps)):
        key = i % gop == 0
        n = 20000 if key else max(20, int(size + rng.uniform(-jitter, jitter)))
        out.append((t0 + i / fps, gate.feed(t0 + i / fps, n, key)))
    return [(t, ev) for t, ev in out if ev]


def test_struct_layout_matches_c(lib):
    insp = Inspector(GateConfig(), lib)
    for i in range(50):
        insp.process(100, i % 10 == 0)
    assert 90 < insp.baseline < 110  # bpf_slow seeded from P-frames only, read back through ctypes


def test_static_scene_stays_closed(lib):
    g = MotionGate(GateConfig(), lib)
    assert stream(g, 0, 120, size=90) == []
    assert not g.is_open


def test_motion_opens_and_closes_after_hold(lib):
    g = MotionGate(GateConfig(hold_s=4.0), lib)
    stream(g, 0, 60, size=90)  # learn the baseline
    evs = stream(g, 60, 5, size=3000)  # someone walks through: P-frames jump to ~3 KB
    assert evs and evs[0][1] == "open" and evs[0][0] < 60.3  # within a few frames
    evs = stream(g, 65, 15, size=90)
    assert [e for _, e in evs] == ["close"]
    assert 65 + 4 <= evs[0][0] <= 65 + 4 + 2.5  # hold_s after the inspector goes quiet
    assert g.opens == 1 and 5 < g.total_open(80) < 12


def test_tier1_feedback_holds_gate_open(lib):
    g = MotionGate(GateConfig(hold_s=2.0), lib)
    stream(g, 0, 60, size=90)
    stream(g, 60, 1, size=3000)
    for i in range(100):  # bytes back to normal, but YOLO still sees a moving track
        t = 61 + i / 10
        g.tier1_moving(t)
        assert g.feed(t, 90, i % 10 == 0) is None
    assert g.is_open


def test_permanent_scene_change_closes_after_max_open(lib):
    g = MotionGate(GateConfig(hold_s=2.0, max_open_s=30), lib)
    stream(g, 0, 60, size=90)
    evs = stream(g, 60, 60, size=3000)  # lights on: frames stay big for good
    assert [e for _, e in evs][:2] == ["open", "close"] and evs[1][0] <= 60 + 31


def test_busy_scene_still_opens_on_floor(lib):
    # The sample clip: P-frames ~800 B between people, 5-15 KB while someone walks.
    g = MotionGate(GateConfig(hold_s=2.0), lib)
    rng = random.Random(2)
    evs = []
    t = 0.0
    for cycle in range(6):
        for size, secs in ((800, 4), (rng.uniform(5000, 15000), 6)):
            evs += stream(g, t, secs, size=size, jitter=size * 0.3, rng=rng)
            t += secs
    kinds = [e for _, e in evs]
    assert kinds.count("open") >= 5 and kinds.count("open") - kinds.count("close") in (0, 1)


def test_relearn_closes_on_busy_scene_nothing_moving(lib):
    """Trees in wind: frames stay well above the quiet floor but Tier 1 never sees a moving object. With
    relearn_idle_s the gate closes after that long and the floor jumps to the busy level, so the same
    wind no longer reopens it; a real burst above that level still does."""
    g = MotionGate(GateConfig(relearn_idle_s=10.0, max_open_s=120.0), lib)
    t = 0.0
    for _ in range(100):                 # quiet: ~60 B P-frames
        g.feed(t, 60, False); t += 0.1
    events = []
    for i in range(400):                 # wind: 600-900 B for 40 s, no Tier 1 feedback
        ev = g.feed(t, 600 + (i * 37) % 300, False); t += 0.1
        if ev:
            events.append((round(t, 1), ev))
    assert events[0][1] == "open" and ("close" in [e for _, e in events])
    assert g.relearns >= 1 and g.floor >= 600
    assert sum(1 for _, e in events if e == "open") <= 3          # doesn't flap open/closed every frame
    g.feed(t, 5000, False); ev = g.feed(t + 0.1, 5000, False)      # a person: far above the wind
    assert g.is_open


def test_relearn_off_by_default_keeps_old_behaviour(lib):
    g = MotionGate(GateConfig(), lib)
    t = 0.0
    for _ in range(100):
        g.feed(t, 60, False); t += 0.1
    for i in range(400):
        g.feed(t, 600 + (i * 37) % 300, False); t += 0.1
    assert g.relearns == 0 and g.is_open                           # held open until max_open_s


def test_periodic_single_frames_do_not_hold_gate_open(lib):
    """Axis streams: the first P-frame after each keyframe (and another mid-GOP) is several times the quiet
    floor. One such frame a second must not hold an open gate until max_open_s; only a run of frames, the
    same evidence that opens it, keeps it open."""
    g = MotionGate(GateConfig(hold_s=3.0), lib)
    def gop(t, burst=False):
        sizes = [60000, 330, 60, 210, 55, 50, 48, 46, 50, 47]
        if burst:
            sizes[2:8] = [4000] * 6
        for i, n in enumerate(sizes):
            g.feed(t + i / 10, n, i == 0)
    t = 0.0
    for _ in range(30):
        gop(t); t += 1
    assert not g.is_open
    gop(t, burst=True); t += 1        # someone walks through
    assert g.is_open
    for _ in range(10):
        gop(t); t += 1
    assert not g.is_open and g.total_open(t) < 6



def test_quantile_floor_ignores_low_light_noise_but_not_a_person(lib):
    """Dark scene: quiet P-frames spread over 2x. The minimum-tracking floor sits near 70, so half the
    noise frames look like motion and the gate never closes; a floor at the median of quiet frames doesn't."""
    rng = random.Random(3)
    noise = lambda: int(rng.lognormvariate(5.6, 0.4))   # median ~270 B, p90 ~450 B  # noqa: E731
    for q, stays_closed in ((0.0, False), (0.5, True)):
        g = MotionGate(GateConfig(floor_quantile=q), lib)
        t = 0.0
        for i in range(3000):
            g.feed(t, 30000 if i % 10 == 0 else noise(), i % 10 == 0); t += 0.1
        assert (g.total_open(t) < 60) == stays_closed, (q, g.total_open(t))   # of 300 s
    for i in range(30):                                  # a person: +3 KB a frame
        g.feed(t, 30000 if i % 10 == 0 else noise() + 3000, i % 10 == 0); t += 0.1
    assert g.is_open
