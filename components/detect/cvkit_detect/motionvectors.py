"""Does the motion travel, or does it sway? Scored from the encoder's own H.264 motion vectors.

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

Motion vectors need entropy decoding, so this decodes the sub-stream (PyAV/libavcodec, LGPL, with
``flags2=+export_mvs``) in its own thread, only while the gate is open. libavcodec exports motion
vectors for H.264, not HEVC; H.265 cameras get no scores.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field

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


@dataclass
class _Episode:
    started: float
    frames: int = 0
    max_travel_blob: int = 0
    max_travel: int = 0
    sway_sum: float = 0.0
    jitter_sum: float = 0.0
    ticks: int = 0
    dropped: bool = False


@dataclass
class MotionVectorProbe:
    """Decodes one camera's sub-stream while its gate is open and keeps an MVField up to date.

    feed() is called from the ingest thread and never blocks; decoding happens on a worker thread.
    """

    cfg: MVConfig
    codec: str = "h264"
    camera: str = ""
    q: queue.Queue = field(init=False)
    field_: MVField | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    active: bool = False
    decoded: int = 0
    dropped: int = 0
    decode_s: float = 0.0
    episode: _Episode | None = None
    _thread: threading.Thread | None = None

    def __post_init__(self):
        self.q = queue.Queue(maxsize=self.cfg.queue_max)
        self.supported = self.cfg.enabled and self.codec == "h264"
        if self.supported:
            try:
                import av  # noqa: F401
            except ImportError:
                log.warning("%s: PyAV missing, motion-vector scores off", self.camera)
                self.supported = False
        if self.supported:
            self._thread = threading.Thread(target=self._run, name=f"mv-{self.camera}", daemon=True)
            self._thread.start()

    # -- ingest thread ------------------------------------------------------
    def start(self, now: float, gop: list[tuple[bytes, bool]]) -> None:
        """Gate opened: decode from the last keyframe on."""
        if not self.supported or self.active:
            return
        self.active = True
        self._put(("start", now, None))
        for au, key in gop:
            self.feed(au, key, now)

    def feed(self, au: bytes, key: bool, now: float) -> None:
        if self.active:
            self._put(("au", now, au))

    def stop(self, now: float) -> dict | None:
        """Gate closed: stop decoding; returns the episode's summary (frames still queued are not counted)."""
        if not self.active:
            return None
        self.active = False
        self._put(("stop", now, None))
        with self.lock:
            ep, self.episode = self.episode, None
            if ep is None or not ep.frames:
                return None
            t = max(ep.ticks, 1)
            return {"frames": ep.frames, "max_travel_blob": ep.max_travel_blob, "max_travel": ep.max_travel,
                    "mean_sway": round(ep.sway_sum / t, 1), "mean_jitter": round(ep.jitter_sum / t, 1),
                    "dropped": ep.dropped, "cells": self.field_.gw * self.field_.gh if self.field_ else 0}

    def _put(self, item) -> None:
        try:
            self.q.put_nowait(item)
        except queue.Full:
            self.dropped += 1
            if self.episode is not None:
                self.episode.dropped = True

    # -- other threads --------------------------------------------------------
    def score_box(self, bbox) -> dict | None:
        with self.lock:
            return self.field_.score_box(bbox) if self.field_ is not None else None

    def stats(self) -> dict:
        with self.lock:
            sway = self.field_.sway_frac if self.field_ is not None else None
        return {"decoded": self.decoded, "dropped": self.dropped,
                "ms_per_frame": round(1000 * self.decode_s / self.decoded, 2) if self.decoded else None,
                "sway_frac": None if sway is None else round(sway, 3)}

    # -- worker -----------------------------------------------------------------
    def _run(self) -> None:
        import av
        ctx = None
        decoding = False
        last_tick = 0.0
        while True:
            kind, now, au = self.q.get()
            if kind == "start":
                # One decoder per camera for the life of the probe, single-threaded (a sub-stream is small,
                # and frame threads hold a set of frame buffers each), flushed between gate openings. A new
                # threaded context per opening grew the process by ~60 MB/min on the Pi (PyAV 14.2).
                if ctx is not None:
                    try:
                        ctx.flush_buffers()
                    except Exception:  # noqa: BLE001
                        ctx = None
                if ctx is None:
                    ctx = av.CodecContext.create("h264", "r")
                    ctx.options = {"flags2": "+export_mvs"}
                    ctx.thread_count = 1
                    ctx.thread_type = "NONE"
                with self.lock:
                    if self.field_ is not None:
                        self.field_.reset()
                    self.episode = _Episode(now)
                last_tick = now
                decoding = True
                continue
            if kind == "stop":
                decoding = False
                continue
            if ctx is None or not decoding:
                continue
            t0 = time.perf_counter()
            try:
                frames = ctx.decode(av.Packet(au))
            except Exception as ex:  # noqa: BLE001  a damaged AU must not stop the probe
                log.debug("%s: mv decode: %s", self.camera, ex)
                continue
            for fr in frames:
                self._frame(fr, now)
                if now - last_tick >= 1.0:
                    last_tick = now
                    self._tick()
            self.decode_s += time.perf_counter() - t0

    def _frame(self, fr, now: float) -> None:
        self.decoded += 1
        with self.lock:
            if self.field_ is None or (self.field_.width, self.field_.height) != (fr.width, fr.height):
                self.field_ = MVField(self.cfg, fr.width, fr.height)
            f = self.field_
        sd = fr.side_data.get("MOTION_VECTORS")
        if sd is None:
            x = y = dx = dy = area = np.zeros(0)
        else:
            a = sd.to_ndarray()
            a = a[a["source"] < 0]      # vectors pointing at a past frame
            s = np.maximum(a["motion_scale"].astype(np.float32), 1.0)
            x, y = a["dst_x"], a["dst_y"]
            dx, dy = a["motion_x"] / s, a["motion_y"] / s
            area = a["w"].astype(np.float32) * a["h"] / 256.0   # in 16x16 macroblocks
        with self.lock:
            f.add(now, x, y, dx, dy, area)
            if self.episode is not None:
                self.episode.frames += 1

    def _tick(self) -> None:
        with self.lock:
            f = self.field_
            if f is None:
                return
            c = f.classes()
            if c is None:
                return
            f.learn(c)
            s = f.summary(c)
            ep = self.episode
            if ep is not None:
                ep.ticks += 1
                ep.max_travel_blob = max(ep.max_travel_blob, s["travel_blob"])
                ep.max_travel = max(ep.max_travel, s["travel"])
                ep.sway_sum += s["sway"]
                ep.jitter_sum += s["jitter"]
