"""Does the motion travel, or does it sway? Scored from the encoder's own motion vectors.

The Tier 0 gate only reads frame sizes, and in wind a tree makes P-frames as big as a person does.
The motion vectors the encoder already computed tell the two apart. Leaves, water, IR noise and
insects go back and forth, so over a few seconds their vectors cancel. A person or a car keeps going
one way, so theirs add up. For each cell of a coarse grid:

    efficiency = |sum of the vectors| / sum of |each vector|      (0 = cancels out, 1 = straight line)

measured over a long window (``long_s``, longer than a branch's sway period of a few seconds), and
again chunk by chunk (``short_s`` chunks, summed: |v1| + |v2| + ... over the same total). Each active
cell is then classed as:

    travel   efficiency over the long window >= travel_eff         a person, a car
    sway     each chunk coherent, the long window not              branches, flags, waves
    jitter   neither                                               IR noise, insects, compression noise

This runs in shadow mode: it changes no decision. Events get an ``mv`` block (how much of the box's
motion travels), each gate close gets an episode summary, and the camera keeps a sway map: the share
of the frame that sways again and again, a scene feature for the context bandits.

Motion vectors need entropy decoding. MotionVectorProbe does that in C: libemd_mvprobe.so
(components/emd/src/emd_mvprobe.c, emd_mvgrid.c), loaded with ctypes like the Tier 0 inspector. It
decodes the sub-stream with libavcodec (LGPL, linked dynamically, ``+export_mvs``, one thread) on its
own worker thread, only while the gate is open, and keeps the grid with running sums. H.264 always;
H.265 only with a libavcodec carrying cvkit's HEVC motion-vector export patch (it then skips pixel
reconstruction entirely, ``mvs_only``). Without the library, or for H.265 on a stock libavcodec, the
camera gets no scores and a warning.

MVField below is the same scoring in numpy. It is the reference the C code is tested against
(tests/test_mvprobe_parity.py) and what the offline tools (tools/mv_replay.py, tools/mv_cdnet.py) use.
"""

from __future__ import annotations

import ctypes
import logging
import math
import os
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)


@dataclass
class MVConfig:
    enabled: bool = True
    grid_w: int = 32             # cells across; rows follow the aspect ratio
    long_s: float = 4.0          # longer than a sway period
    short_s: float = 0.5         # chunk length: shorter than half a sway period
    active_frac: float = 0.006   # a cell is active when its motion over long_s adds up to this share of the frame width
    travel_eff: float = 0.6
    sway_eff: float = 0.35       # long-window efficiency below this ...
    sway_short_eff: float = 0.6  # ... after short-window efficiency above this = sway
    sway_alpha: float = 0.05     # learning rate of the sway map (per analysed second)
    sway_map_min: float = 0.3    # a cell counts as "a swaying part of the scene" above this
    global_comp: bool = True     # subtract the camera's own movement (median vector) each frame
    queue_max: int = 120         # access units waiting to be decoded; more and the episode is dropped
    queue_bytes: int = 2 << 20   # bytes of access units waiting to be decoded (per camera)
    sync: bool = False           # decode inside feed() on the ingest thread instead of a worker


TILE = 16  # px: an H.264 macroblock, the largest block H.264 gives a vector for


def tile_blocks(x, y, w, h, dx, dy):
    """libavcodec's motion vectors as 16x16 tiles: (x, y, dx, dy, area) for MVField.add.

    H.264 blocks are 16x16 at most, and pass through unchanged. An H.265 prediction unit can be up to
    64x64 (and AMP shapes such as 32x8), which at a 32-column grid spans several cells; binned by its
    centre, all its motion would land in one cell. So each block larger than 16 px in either direction
    becomes tiles of at most 16x16, each with the block's vector and its own share of the area (in
    16x16 macroblocks; the weight is unchanged in total). The camera-shake median then also counts a
    big block once per tile, as H.264 counts its many small blocks. emd_mv_tile() in emd_mvgrid.c does
    the same for the live probe.
    """
    x, y = np.asarray(x, np.int32), np.asarray(y, np.int32)
    w, h = np.asarray(w, np.int32), np.asarray(h, np.int32)
    dx, dy = np.asarray(dx, np.float32), np.asarray(dy, np.float32)
    nx, ny = np.maximum((w + TILE - 1) // TILE, 1), np.maximum((h + TILE - 1) // TILE, 1)
    n = nx * ny
    if not len(n) or n.max() == 1:
        return x, y, dx, dy, (w * h).astype(np.float32) / (TILE * TILE)
    rep = np.repeat(np.arange(len(n)), n)
    k = np.arange(int(n.sum())) - np.repeat(np.cumsum(n) - n, n)   # tile index inside its block
    tx, ty = k % nx[rep], k // nx[rep]
    bw, bh = w[rep], h[rep]
    tw, th = np.minimum(TILE, bw - tx * TILE), np.minimum(TILE, bh - ty * TILE)
    ox = x[rep] - bw // 2 + tx * TILE + tw // 2
    oy = y[rep] - bh // 2 + ty * TILE + th // 2
    return ox, oy, dx[rep], dy[rep], (tw * th).astype(np.float32) / (TILE * TILE)


def vectors_from_side_data(a) -> tuple:
    """A PyAV MOTION_VECTORS array (``side_data.to_ndarray()``) -> (x, y, dx, dy, area) for MVField.add,
    as the live probe takes them: vectors into the past only, in pixels, tiled (tile_blocks)."""
    a = a[a["source"] < 0]
    s = np.maximum(a["motion_scale"].astype(np.float32), 1.0)
    return tile_blocks(a["dst_x"], a["dst_y"], a["w"], a["h"], a["motion_x"] / s, a["motion_y"] / s)


class MVField:
    """Per-frame motion vectors accumulated on a grid; the scoring, with no decoder (testable)."""

    def __init__(self, cfg: MVConfig, width: int, height: int):
        self.cfg, self.width, self.height = cfg, width, height
        self.gw = cfg.grid_w
        self.gh = max(1, round(cfg.grid_w * height / width))
        self.frames: deque = deque()     # (t, vec (gh,gw,2), mag (gh,gw))
        self.sway_map = np.zeros((self.gh, self.gw), np.float32)

    def add(self, t: float, x, y, dx, dy, area=None) -> None:
        """One frame's vectors: block centres (x, y) in pixels, displacement (dx, dy) in pixels."""
        vec = np.zeros((self.gh, self.gw, 2), np.float32)
        mag = np.zeros((self.gh, self.gw), np.float32)
        if len(x):
            # float first: libavcodec gives int16 coordinates, and x * grid_w overflows int16 past 1024 px
            cx = np.clip((np.asarray(x, np.float32) * self.gw / self.width).astype(int), 0, self.gw - 1)
            cy = np.clip((np.asarray(y, np.float32) * self.gh / self.height).astype(int), 0, self.gh - 1)
            wgt = np.ones(len(cx), np.float32) if area is None else np.asarray(area, np.float32)
            dx = np.asarray(dx, np.float32)
            dy = np.asarray(dy, np.float32)
            if self.cfg.global_comp and len(dx) >= 8:
                # the camera itself moving (a mount shaking in wind, PTZ drift) shifts every block the
                # same way; the median over all blocks is that shift (0 for a still camera)
                dx = dx - np.median(dx)
                dy = dy - np.median(dy)
            dx, dy = dx * wgt, dy * wgt
            np.add.at(vec, (cy, cx, 0), dx)
            np.add.at(vec, (cy, cx, 1), dy)
            np.add.at(mag, (cy, cx), np.hypot(dx, dy))
        self.frames.append((t, vec, mag))
        while self.frames and t - self.frames[0][0] > self.cfg.long_s:
            self.frames.popleft()

    def reset(self) -> None:
        self.frames.clear()

    def _sums(self, since: float):
        v = np.zeros((self.gh, self.gw, 2), np.float32)
        m = np.zeros((self.gh, self.gw), np.float32)
        for t, vec, mag in self.frames:
            if t >= since:
                v += vec
                m += mag
        return v, m

    def classes(self) -> dict | None:
        """Cell classes over the current window, or None before there is a window's worth of frames."""
        if len(self.frames) < 3:
            return None
        t1 = self.frames[-1][0]
        span = t1 - self.frames[0][0]
        if span < 0.5 * self.cfg.long_s:
            return None
        v, m = self._sums(-1e18)
        # chunked: the vector sum of each short chunk, then the magnitudes of those sums added up
        chunk = np.zeros((self.gh, self.gw), np.float32)
        t_start = self.frames[0][0]
        cv = np.zeros((self.gh, self.gw, 2), np.float32)
        k = 0
        for t, vec, _ in self.frames:
            if int((t - t_start) / self.cfg.short_s) != k:
                chunk += np.hypot(cv[..., 0], cv[..., 1])
                cv[:] = 0
                k = int((t - t_start) / self.cfg.short_s)
            cv += vec
        chunk += np.hypot(cv[..., 0], cv[..., 1])
        # scale the threshold to the window actually covered (the start of an episode is short)
        active = m >= self.cfg.active_frac * self.width * (span / self.cfg.long_s)
        eff = np.where(active, np.hypot(v[..., 0], v[..., 1]) / np.maximum(m, 1e-6), 0.0)
        eff_s = np.where(active, chunk / np.maximum(m, 1e-6), 0.0)
        travel = active & (eff >= self.cfg.travel_eff)
        sway = active & (eff < self.cfg.sway_eff) & (eff_s >= self.cfg.sway_short_eff)
        jitter = active & ~travel & ~sway
        return {"active": active, "eff": eff, "travel": travel, "sway": sway, "jitter": jitter}

    def learn(self, c: dict) -> None:
        a = self.cfg.sway_alpha
        self.sway_map = (1 - a) * self.sway_map + a * c["sway"].astype(np.float32)

    @property
    def sway_frac(self) -> float:
        return float((self.sway_map >= self.cfg.sway_map_min).mean())

    @staticmethod
    def largest_blob(mask: np.ndarray) -> int:
        if not mask.any():
            return 0
        import cv2
        n, _, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), connectivity=8)
        return int(stats[1:, cv2.CC_STAT_AREA].max()) if n > 1 else 0

    def summary(self, c: dict) -> dict:
        n = c["active"].sum()
        return {"active": int(n), "travel": int(c["travel"].sum()), "sway": int(c["sway"].sum()),
                "jitter": int(c["jitter"].sum()), "travel_blob": self.largest_blob(c["travel"]),
                "cells": self.gw * self.gh}

    def score_box(self, bbox) -> dict | None:
        """How the motion inside a normalised box behaves: travel share and median efficiency."""
        c = self.classes()
        if c is None:
            return None
        x0, y0, x1, y1 = bbox
        sl = (slice(max(0, int(y0 * self.gh)), max(1, int(np.ceil(y1 * self.gh)))),
              slice(max(0, int(x0 * self.gw)), max(1, int(np.ceil(x1 * self.gw)))))
        act = c["active"][sl]
        if not act.any():
            return {"active": 0, "travel": 0.0, "eff": 0.0}
        return {"active": int(act.sum()), "travel": round(float(c["travel"][sl][act].mean()), 3),
                "eff": round(float(np.median(c["eff"][sl][act])), 3),
                "sway": round(float(c["sway"][sl][act].mean()), 3)}


# -- libemd_mvprobe.so -----------------------------------------------------------------------------

LIB_ENV = "CVKIT_EMD_MVPROBE"
LIB_PATHS = ("/opt/cvkit/lib/libemd_mvprobe.so", "/usr/lib/cvkit-detect/libemd_mvprobe.so")
CODECS = {"h264": 0, "h265": 1}


class _Cfg(ctypes.Structure):
    _fields_ = [("grid_w", ctypes.c_uint32), ("long_s", ctypes.c_double), ("short_s", ctypes.c_double),
                ("active_frac", ctypes.c_double), ("travel_eff", ctypes.c_double),
                ("sway_eff", ctypes.c_double), ("sway_short_eff", ctypes.c_double),
                ("sway_alpha", ctypes.c_double), ("sway_map_min", ctypes.c_double),
                ("global_comp", ctypes.c_bool), ("queue_max", ctypes.c_uint32),
                ("queue_bytes", ctypes.c_uint32), ("sync", ctypes.c_bool)]

    @classmethod
    def of(cls, c: MVConfig) -> "_Cfg":
        return cls(c.grid_w, c.long_s, c.short_s, c.active_frac, c.travel_eff, c.sway_eff, c.sway_short_eff,
                   c.sway_alpha, c.sway_map_min, c.global_comp, c.queue_max, c.queue_bytes, c.sync)


class _MV(ctypes.Structure):
    _fields_ = [("x", ctypes.c_int16), ("y", ctypes.c_int16), ("dx", ctypes.c_float),
                ("dy", ctypes.c_float), ("area", ctypes.c_float)]


MV_DTYPE = np.dtype([("x", np.int16), ("y", np.int16), ("dx", np.float32), ("dy", np.float32),
                     ("area", np.float32)], align=True)


class _Classes(ctypes.Structure):
    _fields_ = [("cap", ctypes.c_uint32), ("gw", ctypes.c_uint32), ("gh", ctypes.c_uint32),
                ("cls", ctypes.POINTER(ctypes.c_uint8)), ("eff", ctypes.POINTER(ctypes.c_float)),
                ("fwork", ctypes.POINTER(ctypes.c_float)), ("uwork", ctypes.POINTER(ctypes.c_uint32))]


class _Summary(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint32) for n in ("active", "travel", "sway", "jitter", "travel_blob", "cells")]


class _Box(ctypes.Structure):
    _fields_ = [("active", ctypes.c_uint32), ("travel", ctypes.c_double), ("sway", ctypes.c_double),
                ("eff", ctypes.c_float)]


class _Episode(ctypes.Structure):
    _fields_ = [("frames", ctypes.c_uint32), ("max_travel_blob", ctypes.c_uint32),
                ("max_travel", ctypes.c_uint32), ("ticks", ctypes.c_uint32), ("mean_sway", ctypes.c_double),
                ("mean_jitter", ctypes.c_double), ("dropped", ctypes.c_bool), ("cells", ctypes.c_uint32)]


class _Stats(ctypes.Structure):
    _fields_ = [("decoded", ctypes.c_uint64), ("dropped", ctypes.c_uint64), ("mv_frames", ctypes.c_uint64),
                ("busy_ns", ctypes.c_uint64), ("queued", ctypes.c_uint64), ("sway_frac", ctypes.c_float),
                ("mvs_only", ctypes.c_bool)]


INACTIVE, TRAVEL, SWAY, JITTER = 0, 1, 2, 3
_lib = None


def load_library(path: str | None = None) -> ctypes.CDLL:
    """libemd_mvprobe.so: $CVKIT_EMD_MVPROBE, /opt/cvkit/lib, or next to this module.

    A candidate that exists but does not load (say, linked to cvkit's patched libavcodec in
    /opt/cvkit/ffmpeg, which has since been removed) is logged and the next one tried."""
    global _lib
    if _lib is not None and path is None:
        return _lib
    candidates = [path] if path else [os.environ.get(LIB_ENV), *LIB_PATHS,
                                      str(Path(__file__).with_name("libemd_mvprobe.so"))]
    errors = []
    for c in candidates:
        if c and Path(c).exists():
            try:
                lib = ctypes.CDLL(c)
            except OSError as ex:
                log.warning("motion vectors: %s does not load: %s", c, ex)
                errors.append(f"{c}: {ex}")
                continue
            P, d, u32, b = ctypes.c_void_p, ctypes.c_double, ctypes.c_uint32, ctypes.c_bool
            sigs = {
                "emd_mvcfg_default": (None, [ctypes.POINTER(_Cfg)]),
                "emd_mvgrid_create": (P, [ctypes.POINTER(_Cfg), u32, u32]),
                "emd_mvgrid_destroy": (None, [P]),
                "emd_mvgrid_dims": (None, [P, ctypes.POINTER(u32), ctypes.POINTER(u32)]),
                "emd_mvgrid_frames": (u32, [P]),
                "emd_mvgrid_add": (ctypes.c_int, [P, d, P, ctypes.c_size_t]),
                "emd_mvgrid_reset": (None, [P]),
                "emd_mvgrid_classes": (ctypes.c_int, [P, ctypes.POINTER(_Classes)]),
                "emd_mvgrid_learn": (None, [P, ctypes.POINTER(_Classes)]),
                "emd_mvgrid_sway_frac": (d, [P]),
                "emd_mvclasses_summary": (None, [ctypes.POINTER(_Classes), ctypes.POINTER(_Summary)]),
                "emd_mvclasses_score_box": (None, [ctypes.POINTER(_Classes), d, d, d, d, ctypes.POINTER(_Box)]),
                "emd_mvprobe_create": (P, [ctypes.POINTER(_Cfg), ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t]),
                "emd_mvprobe_destroy": (None, [P]),
                "emd_mvprobe_codec_supported": (b, [ctypes.c_int]),
                "emd_mvprobe_start": (None, [P, d]),
                "emd_mvprobe_feed": (ctypes.c_int, [P, ctypes.c_char_p, ctypes.c_size_t, d]),
                "emd_mvprobe_stop": (b, [P, d, ctypes.POINTER(_Episode)]),
                "emd_mvprobe_classes": (ctypes.c_int, [P, ctypes.POINTER(_Classes)]),
                "emd_mvprobe_summary": (ctypes.c_int, [P, ctypes.POINTER(_Summary)]),
                "emd_mvprobe_score_box": (ctypes.c_int, [P, d, d, d, d, ctypes.POINTER(_Box)]),
                "emd_mvprobe_stats": (None, [P, ctypes.POINTER(_Stats)]),
                "emd_mvprobe_drain": (b, [P, u32]),
                "emd_mv_tile_count": (u32, [u32, u32]),
                "emd_mv_tile": (u32, [ctypes.c_int32, ctypes.c_int32, u32, u32, ctypes.c_float, ctypes.c_float, P]),
                "emd_mvprobe_libav": (None, [ctypes.c_char_p, ctypes.c_size_t]),
            }
            for name, (res, args) in sigs.items():
                fn = getattr(lib, name)
                fn.restype, fn.argtypes = res, args
            if path is None:
                _lib = lib
                log.info("motion vectors: %s (%s); H.265: %s", c, libav_info(lib),
                         "yes" if lib.emd_mvprobe_codec_supported(CODECS["h265"]) else
                         "no (this libavcodec has no HEVC motion-vector export)")
            return lib
    if errors:
        raise OSError("libemd_mvprobe.so does not load: " + "; ".join(errors))
    raise FileNotFoundError(f"libemd_mvprobe.so not found (set {LIB_ENV}); tried {candidates}")


def libav_info(lib: ctypes.CDLL | None = None) -> str:
    """"libavcodec 61.19.101, LGPL version 2.1 or later": the libavcodec the probe runs on, and its
    licence as it reports it at run time."""
    buf = ctypes.create_string_buffer(128)
    (lib or load_library()).emd_mvprobe_libav(buf, len(buf))
    return buf.value.decode(errors="replace")


class _ClassesBuf:
    """numpy-backed emd_mvclasses_t."""

    def __init__(self, cap: int):
        self.cls = np.zeros(cap, np.uint8)
        self.eff = np.zeros(cap, np.float32)
        self.fwork = np.zeros(cap, np.float32)
        self.uwork = np.zeros(cap, np.uint32)
        self.c = _Classes(cap, 0, 0, self.cls.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                          self.eff.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                          self.fwork.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                          self.uwork.ctypes.data_as(ctypes.POINTER(ctypes.c_uint32)))

    def as_dict(self) -> dict:
        """The same dict as MVField.classes()."""
        gh, gw = self.c.gh, self.c.gw
        cls = self.cls[:gw * gh].reshape(gh, gw).copy()
        return {"active": cls != INACTIVE, "eff": self.eff[:gw * gh].reshape(gh, gw).copy(),
                "travel": cls == TRAVEL, "sway": cls == SWAY, "jitter": cls == JITTER}


def _box_dict(b: _Box) -> dict:
    if not b.active:
        return {"active": 0, "travel": 0.0, "eff": 0.0}
    return {"active": int(b.active), "travel": round(b.travel, 3), "eff": round(float(b.eff), 3),
            "sway": round(b.sway, 3)}


class MVGrid:
    """The C grid (emd_mvgrid) with MVField's interface: for the parity test and tools."""

    def __init__(self, cfg: MVConfig, width: int, height: int, lib: ctypes.CDLL | None = None):
        self.lib = lib or load_library()
        self.cfg, self.width, self.height = cfg, width, height
        self._g = self.lib.emd_mvgrid_create(ctypes.byref(_Cfg.of(cfg)), width, height)
        if not self._g:
            raise ValueError("emd_mvgrid_create failed")
        gw, gh = ctypes.c_uint32(), ctypes.c_uint32()
        self.lib.emd_mvgrid_dims(self._g, ctypes.byref(gw), ctypes.byref(gh))
        self.gw, self.gh = gw.value, gh.value
        self._buf = _ClassesBuf(self.gw * self.gh)

    def __del__(self):
        if getattr(self, "_g", None):
            self.lib.emd_mvgrid_destroy(self._g)
            self._g = None

    def add(self, t: float, x, y, dx, dy, area=None) -> None:
        a = np.zeros(len(x), MV_DTYPE)
        if len(x):
            a["x"], a["y"] = x, y
            a["dx"], a["dy"] = np.asarray(dx, np.float32), np.asarray(dy, np.float32)
            a["area"] = 1.0 if area is None else np.asarray(area, np.float32)
        self.lib.emd_mvgrid_add(self._g, t, a.ctypes.data, len(a))

    def reset(self) -> None:
        self.lib.emd_mvgrid_reset(self._g)

    def _classes(self) -> bool:
        return self.lib.emd_mvgrid_classes(self._g, ctypes.byref(self._buf.c)) == 1

    def classes(self) -> dict | None:
        return self._buf.as_dict() if self._classes() else None

    def learn(self, c: dict | None = None) -> None:
        if self._classes():
            self.lib.emd_mvgrid_learn(self._g, ctypes.byref(self._buf.c))

    @property
    def sway_frac(self) -> float:
        return float(self.lib.emd_mvgrid_sway_frac(self._g))

    def summary(self, c: dict | None = None) -> dict | None:
        if not self._classes():
            return None
        s = _Summary()
        self.lib.emd_mvclasses_summary(ctypes.byref(self._buf.c), ctypes.byref(s))
        return {k: int(getattr(s, k)) for k, _ in _Summary._fields_}

    def score_box(self, bbox) -> dict | None:
        if not self._classes():
            return None
        b = _Box()
        self.lib.emd_mvclasses_score_box(ctypes.byref(self._buf.c), *map(float, bbox), ctypes.byref(b))
        return _box_dict(b)


class MotionVectorProbe:
    """Decodes one camera's sub-stream while its gate is open and scores its motion vectors (in C).

    start / feed / stop are called from the ingest thread; feed() only copies the access unit into the
    probe's queue (decoding runs on the probe's own thread). score_box() and stats() may be called from
    any thread.
    """

    def __init__(self, cfg: MVConfig, codec: str = "h264", camera: str = ""):
        self.cfg, self.codec, self.camera = cfg, codec, camera
        self.active = False
        self._p = None
        self._lib = None
        self._warned_no_mvs = False
        self.supported = False
        if not cfg.enabled:
            return
        if codec not in CODECS:
            log.warning("%s: motion vectors: unknown codec %r, no scores", camera, codec)
            return
        try:
            self._lib = load_library()
        except (OSError, FileNotFoundError) as ex:
            log.warning("%s: motion vectors off: %s", camera, ex)
            return
        err = ctypes.create_string_buffer(160)
        self._p = self._lib.emd_mvprobe_create(ctypes.byref(_Cfg.of(cfg)), CODECS[codec], err, len(err))
        if not self._p:
            log.warning("%s: motion vectors off for %s: %s", camera, codec, err.value.decode(errors="replace"))
            return
        self.supported = True

    def close(self) -> None:
        if self._p:
            self._lib.emd_mvprobe_destroy(self._p)
            self._p = None
            self.supported = False

    def __del__(self):
        self.close()

    # -- ingest thread ------------------------------------------------------
    def start(self, now: float, gop: list[tuple[bytes, bool]]) -> None:
        """Gate opened: decode from the last keyframe on."""
        if not self.supported or self.active:
            return
        self.active = True
        self._lib.emd_mvprobe_start(self._p, now)
        for au, key in gop:
            self.feed(au, key, now)

    def feed(self, au: bytes, key: bool, now: float) -> None:
        if self.active:
            self._lib.emd_mvprobe_feed(self._p, au, len(au), now)

    def stop(self, now: float) -> dict | None:
        """Gate closed: stop decoding; returns the episode's summary (frames still queued are not counted)."""
        if not self.active:
            return None
        self.active = False
        ep = _Episode()
        if not self._lib.emd_mvprobe_stop(self._p, now, ctypes.byref(ep)):
            return None
        return {"frames": ep.frames, "max_travel_blob": ep.max_travel_blob, "max_travel": ep.max_travel,
                "mean_sway": round(ep.mean_sway, 1), "mean_jitter": round(ep.mean_jitter, 1),
                "dropped": bool(ep.dropped), "cells": ep.cells}

    # -- other threads --------------------------------------------------------
    def score_box(self, bbox) -> dict | None:
        if not self.supported:
            return None
        b = _Box()
        if self._lib.emd_mvprobe_score_box(self._p, *map(float, bbox), ctypes.byref(b)) != 1:
            return None
        return _box_dict(b)

    def summary(self) -> dict | None:
        if not self.supported:
            return None
        s = _Summary()
        if self._lib.emd_mvprobe_summary(self._p, ctypes.byref(s)) != 1:
            return None
        return {k: int(getattr(s, k)) for k, _ in _Summary._fields_}

    def stats(self) -> dict:
        if not self.supported:
            return {"decoded": 0, "dropped": 0, "ms_per_frame": None, "sway_frac": None, "mv_frames": 0,
                    "mvs_only": False}
        st = _Stats()
        self._lib.emd_mvprobe_stats(self._p, ctypes.byref(st))
        if st.decoded >= 50 and st.mv_frames == 0 and not self._warned_no_mvs:
            self._warned_no_mvs = True
            log.warning("%s: %d frames decoded but none carried motion vectors", self.camera, st.decoded)
        sway = None if math.isnan(st.sway_frac) else round(float(st.sway_frac), 3)
        return {"decoded": st.decoded, "dropped": st.dropped,
                "ms_per_frame": round(st.busy_ns / 1e6 / st.decoded, 2) if st.decoded else None,
                "sway_frac": sway, "mv_frames": st.mv_frames, "mvs_only": bool(st.mvs_only)}

    def drain(self, timeout_s: float = 20.0) -> bool:
        """Wait until everything fed so far is decoded (tests, tools)."""
        return bool(self.supported and self._lib.emd_mvprobe_drain(self._p, int(timeout_s * 1000)))
