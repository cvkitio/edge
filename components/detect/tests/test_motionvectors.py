import math

import numpy as np
import pytest

from pathlib import Path

from cvkit_detect.motionvectors import MotionVectorProbe, MVConfig, MVField, tile_blocks, vectors_from_side_data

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
    assert p.stats() == {"decoded": 0, "dropped": 0, "ms_per_frame": None, "sway_frac": None, "mv_frames": 0,
                         "mvs_only": False}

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
    assert set(st) == {"decoded", "dropped", "ms_per_frame", "sway_frac", "mv_frames", "mvs_only"}
    assert st["mv_frames"] > 0 and not st["mvs_only"]
    assert set(ep) == {"frames", "max_travel_blob", "max_travel", "mean_sway", "mean_jitter", "dropped", "cells"}
    p.close()


# -- H.265: prediction units up to 64x64, tiled to 16x16 -------------------------------------------

def test_h264_blocks_pass_through_untiled():
    x, y = np.array([8, 24, 36]), np.array([8, 8, 40])
    w, h = np.array([16, 16, 8]), np.array([16, 8, 4])
    ox, oy, dx, dy, area = tile_blocks(x, y, w, h, [1, 2, 3], [0, 0, 1])
    assert list(ox) == [8, 24, 36] and list(oy) == [8, 8, 40]
    assert np.allclose(area, [1.0, 0.5, 0.125]) and list(dx) == [1, 2, 3]


def test_a_64x64_pu_becomes_16_tiles_with_the_same_total_weight():
    ox, oy, dx, dy, area = tile_blocks([96], [64], [64], [64], [3.0], [0.5])
    assert len(ox) == 16
    assert sorted(set(ox.tolist())) == [72, 88, 104, 120] and sorted(set(oy.tolist())) == [40, 56, 72, 88]
    assert np.all(dx == 3.0) and np.all(dy == 0.5) and math.isclose(area.sum(), 16.0)
    # AMP shapes: 32x8 -> two 16x8; 24x32 -> 16 and 8 wide, two rows
    ox, oy, _, _, area = tile_blocks([16, 12], [4, 16], [32, 24], [8, 32], [1, 0], [1, 0])
    assert list(ox[:2]) == [8, 24] and list(oy[:2]) == [4, 4] and math.isclose(area[:2].sum(), 1.0)
    assert list(ox[2:]) == [8, 20, 8, 20] and math.isclose(area[2:].sum(), 24 * 32 / 256)


def test_tiles_match_the_c_probe():
    """tile_blocks (numpy, for the offline tools) and emd_mv_tile (C, the live probe) must agree."""
    import ctypes
    from cvkit_detect.motionvectors import MV_DTYPE
    lib = _lib_or_skip()
    rng = np.random.default_rng(7)
    sizes = [(64, 64), (32, 32), (16, 16), (8, 8), (64, 32), (32, 64), (32, 8), (32, 24), (16, 4), (16, 12),
             (64, 16), (64, 48), (8, 4), (4, 8), (48, 64), (0, 32)]
    for w, h in sizes:
        cx, cy = int(rng.integers(32, 1900)), int(rng.integers(32, 1060))
        dx, dy = float(rng.normal()), float(rng.normal())
        n = lib.emd_mv_tile_count(w, h)
        out = np.zeros(n, MV_DTYPE)
        assert lib.emd_mv_tile(cx, cy, w, h, dx, dy, out.ctypes.data_as(ctypes.c_void_p)) == n
        ox, oy, odx, ody, area = tile_blocks([cx], [cy], [w], [h], [dx], [dy])
        assert len(ox) == n, (w, h)
        assert list(out["x"]) == list(ox) and list(out["y"]) == list(oy), (w, h)
        assert np.allclose(out["area"], area) and np.allclose(out["dx"], odx) and np.allclose(out["dy"], ody)


def test_tiled_pu_scores_like_the_macroblocks_it_covers():
    """A car coded as one 64x64 PU per frame must light up the cells it covers, as H.264's 16
    macroblocks would, not one cell."""
    cfg = MVConfig(global_comp=False)
    big, mbs = MVField(cfg, W, H), MVField(cfg, W, H)
    for i in range(40):
        t = i / FPS
        big.add(t, *tile_blocks([320], [180], [64], [64], [4.0], [0.0]))
        xs, ys = blocks(288, 148, 352, 212)
        mbs.add(t, xs, ys, np.full(xs.shape, 4.0), np.zeros(xs.shape), np.ones(xs.shape))
    a, b = big.classes(), mbs.classes()
    assert (a["travel"] == b["travel"]).all() and a["travel"].sum() == 16


def test_vectors_from_side_data_keeps_the_past_and_tiles():
    a = np.zeros(3, dtype=[("source", "i4"), ("w", "u1"), ("h", "u1"), ("src_x", "i2"), ("src_y", "i2"),
                           ("dst_x", "i2"), ("dst_y", "i2"), ("flags", "u8"), ("motion_x", "i4"),
                           ("motion_y", "i4"), ("motion_scale", "u2")])
    a["source"] = [-1, 1, -1]
    a["w"], a["h"] = [32, 16, 16], [32, 16, 16]
    a["dst_x"], a["dst_y"] = [16, 100, 200], [16, 100, 8]
    a["motion_x"], a["motion_scale"] = [8, 4, 2], 4
    x, y, dx, dy, area = vectors_from_side_data(a)
    assert len(x) == 5                       # 4 tiles + 1; the future-pointing vector is dropped
    assert list(dx) == [2.0] * 4 + [0.5] and math.isclose(area.sum(), 5.0)


FIXTURES = Path(__file__).resolve().parents[2] / "emd" / "tests" / "fixtures" / "mvprobe"


def _aud_split(data: bytes, hevc: bool) -> list[bytes]:
    starts = [i for i in range(len(data) - 4) if data[i:i + 3] == b"\0\0\1" and
              (((data[i + 3] >> 1) & 0x3F) == 35 if hevc else (data[i + 3] & 0x1F) == 9)]
    starts = [s - 1 if s and data[s - 1] == 0 else s for s in starts]
    return [data[a:b] for a, b in zip(starts, starts[1:] + [len(data)])]


def test_h265_probe_tells_walker_from_swayer():
    """The live probe on a real H.265 stream (P-frames, one reference, like a camera). Needs
    libemd_mvprobe.so on a libavcodec with cvkit's HEVC export patch (components/detect/ffmpeg)."""
    lib = _lib_or_skip()
    if not lib.emd_mvprobe_codec_supported(1):
        pytest.skip("this libavcodec exports no HEVC motion vectors (stock build)")
    aus = _aud_split((FIXTURES / "walker_320x180.h265").read_bytes(), hevc=True)
    assert len(aus) == 90
    p = MotionVectorProbe(MVConfig(), "h265", "cam")
    assert p.supported
    t0, fw, fh = 1000.0, 320, 180
    p.start(t0, [])
    for i, au in enumerate(aus):
        p.feed(au, i % 30 == 0, t0 + i / 15)
    assert p.drain(20)
    n = len(aus)
    w = p.score_box(((10 + 5 * (n - 30)) / fw, 40 / fh, (42 + 5 * n) / fw, 72 / fh))
    s = p.score_box((200 / fw, 120 / fh, 290 / fw, 152 / fh))
    assert w["active"] > 0 and w["eff"] > 0.6 and w["travel"] > 0.5, w
    assert s["active"] == 0 or s["eff"] < w["eff"] - 0.3, s
    st = p.stats()
    assert st["mvs_only"] and st["mv_frames"] >= n - 3
    p.close()


def test_a_library_that_does_not_load_falls_through_to_the_next(monkeypatch, tmp_path):
    from cvkit_detect import motionvectors as mv
    real = _lib_or_skip()._name
    broken = tmp_path / "libemd_mvprobe.so"
    broken.write_bytes(b"not an ELF file")      # e.g. linked to a libavcodec that was removed
    monkeypatch.setattr(mv, "_lib", None)
    monkeypatch.delenv(mv.LIB_ENV, raising=False)
    monkeypatch.setattr(mv, "LIB_PATHS", (str(broken), real))
    lib = mv.load_library()
    assert lib._name == real
    assert "libavcodec" in mv.libav_info(lib)
    monkeypatch.setattr(mv, "_lib", None)
    monkeypatch.setattr(mv, "LIB_PATHS", (str(broken),))
    monkeypatch.setattr(mv, "__file__", "/nonexistent/motionvectors.py")
    with pytest.raises(OSError):
        mv.load_library()
    p = MotionVectorProbe(MVConfig(), "h264", "cam")     # no scores, a warning, no crash
    assert not p.supported
