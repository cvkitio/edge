import math

import numpy as np
import pytest

from cvkit_detect.motionvectors import MotionVectorProbe, MVConfig, MVField

W, H, FPS = 640, 360, 10


def blocks(x0, y0, x1, y1, step=16):
    xs, ys = np.meshgrid(np.arange(x0, x1, step) + 8, np.arange(y0, y1, step) + 8)
    return xs.ravel(), ys.ravel()


BG = blocks(0, 0, W, H)


def run(field, seconds, motion, background=True):
    """motion(t) -> list of (x, y, dx, dy) arrays for that frame. Like libavcodec, every other block of
    the frame is reported too, with a zero vector (so the median, the camera's own movement, is 0)."""
    for i in range(int(seconds * FPS)):
        t = i / FPS
        xs, ys, dxs, dys = [], [], [], []
        if background:
            xs.append(BG[0]); ys.append(BG[1]); dxs.append(np.zeros(BG[0].shape)); dys.append(np.zeros(BG[0].shape))
        for x, y, dx, dy in motion(t):
            xs.append(x); ys.append(y); dxs.append(dx); dys.append(dy)
        cat = (lambda a: np.concatenate(a)) if xs else (lambda a: np.zeros(0))
        field.add(t, cat(xs), cat(ys), cat(dxs), cat(dys))


def test_walking_person_travels_and_swaying_tree_does_not():
    f = MVField(MVConfig(), W, H)
    px, py = blocks(100, 150, 140, 250)          # a person walking right at 1.5 px/frame
    tx, ty = blocks(400, 20, 600, 140)           # a tree swaying with a 3 s period
    rng = np.random.default_rng(1)

    def motion(t):
        sway = 6 * math.cos(2 * math.pi * t / 3.0)
        return [(px + 15 * t, py, np.full(px.shape, 1.5), np.zeros(px.shape)),
                (tx, ty, np.full(tx.shape, sway), np.full(tx.shape, 0.3 * sway))]

    run(f, 6, motion)
    c = f.classes()
    person_box = ((100 + 15 * 5) / W, 150 / H, (140 + 15 * 6) / W, 250 / H)
    tree_box = (400 / W, 20 / H, 600 / W, 140 / H)
    p, t = f.score_box(person_box), f.score_box(tree_box)
    assert p["travel"] > 0.8 and p["eff"] > 0.9
    assert t["travel"] < 0.1 and t["eff"] < 0.35
    assert t["sway"] > 0.5                       # coherent over 1 s, cancels over 4 s
    assert c["travel"].sum() > 0 and c["sway"].sum() > 0


def test_ir_noise_is_jitter_not_travel():
    f = MVField(MVConfig(), W, H)
    nx, ny = blocks(0, 0, W, H, step=32)
    rng = np.random.default_rng(2)
    run(f, 5, lambda t: [(nx, ny, rng.normal(0, 3, nx.shape), rng.normal(0, 3, nx.shape))], background=False)
    s = f.summary(f.classes())
    assert s["active"] > 0
    assert s["travel"] < 0.05 * s["active"]
    assert s["travel_blob"] <= 2
    assert s["jitter"] > 0.8 * s["active"]


def test_sway_map_learns_the_tree_not_the_walkway():
    f = MVField(MVConfig(sway_alpha=0.2), W, H)
    tx, ty = blocks(400, 20, 600, 140)

    def motion(t):
        sway = 6 * math.cos(2 * math.pi * t / 3.0)
        return [(tx, ty, np.full(tx.shape, sway), np.zeros(tx.shape))]

    for k in range(10):                          # ten windows, learning once per window
        run(f, 4, lambda t: motion(t + 4 * k))
        c = f.classes()
        if c is not None:
            f.learn(c)
    tree_cells = (140 // (H / f.gh)) * (200 // (W / f.gw))
    assert 0.5 * tree_cells / (f.gw * f.gh) < f.sway_frac < 2 * tree_cells / (f.gw * f.gh)


def test_int16_coordinates_from_libavcodec_do_not_overflow():
    f = MVField(MVConfig(), 3840, 2160)
    x = np.array([3000], np.int16); y = np.array([2000], np.int16)
    for i in range(40):
        f.add(i / FPS, x, y, np.array([2.0]), np.array([0.0]), np.array([50.0]))
    sc = f.score_box((0.75, 0.9, 0.8, 0.95))
    assert sc["active"] == 1 and sc["travel"] == 1.0


def test_camera_shake_is_removed_before_scoring():
    f = MVField(MVConfig(), W, H)
    px, py = blocks(100, 150, 140, 250)

    def motion(t):                               # the whole picture drifts left (mount moving), a person walks right
        shake = np.full(BG[0].shape, -2.0)
        return [(BG[0], BG[1], shake, np.zeros(BG[0].shape)), (px + 15 * t, py, np.full(px.shape, 1.5 - 2.0), np.zeros(px.shape))]

    run(f, 5, motion, background=False)
    s = f.summary(f.classes())
    assert s["active"] < 0.1 * s["cells"]        # the drifting background is not motion, only the walker
    assert s["travel"] >= 0.8 * s["active"]
    assert f.score_box(((100 + 15 * 4) / W, 150 / H, (140 + 15 * 5) / W, 250 / H))["travel"] > 0.8


def test_no_score_before_a_window_of_frames():
    f = MVField(MVConfig(), W, H)
    assert f.classes() is None and f.score_box((0, 0, 1, 1)) is None
    run(f, 0.5, lambda t: [])
    assert f.classes() is None


def _lib_or_skip():
    from cvkit_detect import motionvectors as mv
    try:
        return mv.load_library()
    except (OSError, FileNotFoundError):
        pytest.skip("libemd_mvprobe.so not built (set CVKIT_EMD_MVPROBE)")


def test_unknown_codec_or_missing_library_means_no_scores(monkeypatch):
    p = MotionVectorProbe(MVConfig(), "mjpeg", "cam")
    assert not p.supported
    p.start(0, [(b"x", True)])
    assert not p.active and p.stop(1) is None and p.score_box((0, 0, 1, 1)) is None
    assert p.stats() == {"decoded": 0, "dropped": 0, "ms_per_frame": None, "sway_frac": None}

    from cvkit_detect import motionvectors as mv
    monkeypatch.setattr(mv, "_lib", None)
    monkeypatch.setenv(mv.LIB_ENV, "/nonexistent/libemd_mvprobe.so")
    monkeypatch.setattr(mv, "LIB_PATHS", ())
    monkeypatch.setattr(mv, "__file__", "/nonexistent/motionvectors.py")
    p = MotionVectorProbe(MVConfig(), "h264", "cam")
    assert not p.supported and p.score_box((0, 0, 1, 1)) is None


def test_h265_needs_a_libavcodec_that_exports_hevc_vectors():
    lib = _lib_or_skip()
    p = MotionVectorProbe(MVConfig(), "h265", "cam")
    assert p.supported == bool(lib.emd_mvprobe_codec_supported(1))


def _encode(seconds=5):
    """A real H.264 stream: a square walking right, a square swaying, on textured ground."""
    av = pytest.importorskip("av")
    try:
        ctx = av.CodecContext.create("libx264", "w")
    except Exception:  # noqa: BLE001
        pytest.skip("no libx264 in this PyAV")
    ctx.width, ctx.height, ctx.pix_fmt = W, H, "yuv420p"
    from fractions import Fraction
    ctx.time_base = Fraction(1, FPS)
    ctx.framerate = FPS
    ctx.options = {"preset": "ultrafast", "tune": "zerolatency", "g": "20", "bf": "0"}
    rng = np.random.default_rng(3)
    ground = rng.integers(60, 120, (H, W, 3), dtype=np.uint8)
    pattern = rng.integers(0, 255, (40, 40, 3), dtype=np.uint8)
    aus = []
    for i in range(seconds * FPS):
        img = ground.copy()
        x = 40 + 6 * i
        img[150:190, x:x + 40] = pattern                  # walks right
        sx = 450 + int(20 * math.sin(2 * math.pi * i / (3 * FPS)))
        img[40:80, sx:sx + 40] = pattern                  # sways
        fr = av.VideoFrame.from_ndarray(img, format="rgb24").reformat(format="yuv420p")
        fr.pts = i
        for pkt in ctx.encode(fr):
            aus.append((bytes(pkt), bool(pkt.is_keyframe)))
    for pkt in ctx.encode(None):
        aus.append((bytes(pkt), bool(pkt.is_keyframe)))
    return aus


def test_probe_decodes_a_real_stream_and_tells_walker_from_swayer():
    _lib_or_skip()
    aus = _encode()
    p = MotionVectorProbe(MVConfig(), "h264", "cam")
    assert p.supported
    t0 = 1000.0
    p.start(t0, [])
    for i, (au, key) in enumerate(aus):
        p.feed(au, key, t0 + i / FPS)
    assert p.drain(20)
    n = len(aus)
    walker = ((40 + 6 * (n - 30)) / W, 150 / H, (80 + 6 * n) / W, 190 / H)
    swayer = (430 / W, 40 / H, 510 / W, 80 / H)
    w, s = p.score_box(walker), p.score_box(swayer)
    assert w is not None and w["active"] > 0 and w["eff"] > 0.6, w
    assert s["active"] == 0 or s["eff"] < w["eff"] - 0.3, s
    ep = p.stop(t0 + n / FPS)
    assert ep["frames"] > 0.8 * n and ep["max_travel_blob"] >= 1
    st = p.stats()
    assert st["decoded"] >= ep["frames"] and st["ms_per_frame"] is not None
    assert set(st) == {"decoded", "dropped", "ms_per_frame", "sway_frac"}
    assert set(ep) == {"frames", "max_travel_blob", "max_travel", "mean_sway", "mean_jitter", "dropped", "cells"}
    p.close()
