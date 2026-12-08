"""The C grid (libemd_mvprobe.so, emd_mvgrid) against the numpy reference (MVField), same vectors.

Both get identical frames; their classes, efficiencies, summaries, box scores and sway maps must
agree. The C side keeps its window sums as running sums in double and numpy re-sums float32 frames,
so efficiencies are compared to a tolerance and a class may differ only where the efficiency sits on
a threshold.
"""

import math

import numpy as np
import pytest

from cvkit_detect import motionvectors as mv
from cvkit_detect.motionvectors import MVConfig, MVField

W, H, FPS = 640, 360, 10


@pytest.fixture(scope="module")
def lib():
    try:
        return mv.load_library()
    except (OSError, FileNotFoundError):
        pytest.skip("libemd_mvprobe.so not built (set CVKIT_EMD_MVPROBE)")


def blocks(x0, y0, x1, y1, step=16):
    xs, ys = np.meshgrid(np.arange(x0, x1, step) + 8, np.arange(y0, y1, step) + 8)
    return xs.ravel(), ys.ravel()


BG = blocks(0, 0, W, H)


def frames_walker_tree(seconds=8):
    px, py = blocks(100, 150, 140, 250)
    tx, ty = blocks(400, 20, 600, 140)
    for i in range(int(seconds * FPS)):
        t = i / FPS
        sway = 6 * math.cos(2 * math.pi * t / 3.0)
        x = np.concatenate([BG[0], px + 15 * t, tx])
        y = np.concatenate([BG[1], py, ty])
        dx = np.concatenate([np.zeros(BG[0].shape), np.full(px.shape, 1.5), np.full(tx.shape, sway)])
        dy = np.concatenate([np.zeros(BG[0].shape), np.zeros(px.shape), np.full(tx.shape, 0.3 * sway)])
        yield t, x, y, dx, dy, None


def frames_noise(seconds=6, seed=2):
    rng = np.random.default_rng(seed)
    nx, ny = blocks(0, 0, W, H, step=32)
    for i in range(int(seconds * FPS)):
        yield i / FPS, nx, ny, rng.normal(0, 3, nx.shape), rng.normal(0, 3, nx.shape), None


def frames_shake(seconds=6):
    px, py = blocks(100, 150, 140, 250)
    for i in range(int(seconds * FPS)):
        t = i / FPS
        x = np.concatenate([BG[0], px + 15 * t])
        y = np.concatenate([BG[1], py])
        dx = np.concatenate([np.full(BG[0].shape, -2.0), np.full(px.shape, -0.5)])
        yield t, x, y, dx, np.zeros(x.shape), None


def frames_libav_like(seconds=10, seed=5, fps=12.5):
    """What the decoder hands over: mixed block sizes as weights, quarter-pel vectors, a few vectors
    per cell, a moving blob, swaying patches and noise, an uneven frame rate, 1080p int16 coordinates."""
    rng = np.random.default_rng(seed)
    w, h = 1920, 1080
    for i in range(int(seconds * fps)):
        t = i / fps + rng.uniform(-0.01, 0.01)
        n = 3000
        x = rng.integers(0, w, n).astype(np.int16)
        y = rng.integers(0, h, n).astype(np.int16)
        dx = np.round(rng.normal(0, 0.6, n) * 4) / 4
        dy = np.round(rng.normal(0, 0.6, n) * 4) / 4
        area = rng.choice([0.0625, 0.25, 1.0], n).astype(np.float32)
        blob = (np.abs(x - (200 + 40 * t)) < 120) & (np.abs(y - 600) < 200)
        dx[blob] += 3.0
        sway = (x > 1300) & (y < 400)
        dx[sway] += 5 * math.sin(2 * math.pi * t / 2.5)
        yield t, x, y, dx, dy, area


SCENES = {"walker_tree": (frames_walker_tree, W, H, MVConfig()),
          "noise": (frames_noise, W, H, MVConfig()),
          "shake": (frames_shake, W, H, MVConfig()),
          "shake_off": (frames_shake, W, H, MVConfig(global_comp=False)),
          "libav_like_1080p": (frames_libav_like, 1920, 1080, MVConfig(grid_w=48, short_s=0.4))}


def compare(ref, c, ca, cb):
    assert (ca is None) == (cb is None)
    if ca is None:
        return
    assert (ca["active"] == cb["active"]).all()
    np.testing.assert_allclose(ca["eff"], cb["eff"], rtol=2e-4, atol=2e-5)
    for k in ("travel", "sway", "jitter"):
        diff = ca[k] != cb[k]
        if diff.any():
            # only on a threshold: travel_eff / sway_eff within float rounding
            e = ca["eff"][diff]
            near = np.minimum(np.abs(e - ref.cfg.travel_eff), np.abs(e - ref.cfg.sway_eff))
            assert (near < 1e-4).all(), (k, e)


@pytest.mark.parametrize("scene", sorted(SCENES))
def test_c_grid_matches_mvfield(lib, scene):
    gen, w, h, cfg = SCENES[scene]
    ref, c = MVField(cfg, w, h), mv.MVGrid(cfg, w, h, lib)
    assert (ref.gw, ref.gh) == (c.gw, c.gh)
    boxes = [(0, 0, 1, 1), (0.1, 0.3, 0.4, 0.7), (0.6, 0.0, 1.0, 0.4), (0.5, 0.5, 0.5, 0.5), (-1, -1, 2, 2)]
    checked = 0
    for k, (t, x, y, dx, dy, area) in enumerate(gen()):
        ref.add(t, x, y, dx, dy, area)
        c.add(t, x, y, dx, dy, area)
        if k % 5:
            continue
        ca, cb = ref.classes(), c.classes()
        compare(ref, c, ca, cb)
        if ca is None:
            assert c.score_box((0, 0, 1, 1)) is None
            continue
        checked += 1
        sa, sb = ref.summary(ca), c.summary()
        assert sa == sb
        for b in boxes:
            ba, bb = ref.score_box(b), c.score_box(b)
            assert ba.keys() == bb.keys()
            assert ba["active"] == bb["active"]
            for key in ("travel", "eff", "sway"):
                if key in ba:
                    assert abs(ba[key] - bb[key]) <= 0.0011, (b, key, ba, bb)
        ref.learn(ca)
        c.learn()
        assert abs(ref.sway_frac - c.sway_frac) < 1e-9
    assert checked >= 5
    assert len(ref.frames) == lib.emd_mvgrid_frames(c._g)


def test_reset_and_gap(lib):
    cfg = MVConfig()
    ref, c = MVField(cfg, W, H), mv.MVGrid(cfg, W, H, lib)
    for t, x, y, dx, dy, area in frames_walker_tree(5):
        ref.add(t, x, y, dx, dy, area)
        c.add(t, x, y, dx, dy, area)
    ref.reset()
    c.reset()
    assert ref.classes() is None and c.classes() is None
    for t, x, y, dx, dy, area in frames_walker_tree(5):   # same times again after a reset
        ref.add(100 + t, x, y, dx, dy, area)
        c.add(100 + t, x, y, dx, dy, area)
    compare(ref, c, ref.classes(), c.classes())
    t, x, y, dx, dy, area = next(frames_walker_tree(1))
    ref.add(1000.0, x, y, dx, dy, area)                    # a gap empties the window
    c.add(1000.0, x, y, dx, dy, area)
    assert len(ref.frames) == lib.emd_mvgrid_frames(c._g) == 1


def test_empty_frames(lib):
    cfg = MVConfig()
    ref, c = MVField(cfg, W, H), mv.MVGrid(cfg, W, H, lib)
    for i in range(30):
        ref.add(i / FPS, [], [], [], [])
        c.add(i / FPS, [], [], [], [])
    ca, cb = ref.classes(), c.classes()
    compare(ref, c, ca, cb)
    assert not cb["active"].any()
