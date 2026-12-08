"""Does this box show the same thing that was reported here before? SSIM on a small blurred crop.

Box geometry alone breaks down in infrared at night: a re-detected parked car comes back with a partial
box, or one that straddles the car next to it, and insects keep reopening the gate so the tracker
hands out new ids all night. What *is* in the box hardly changes, though. When an event starts we keep
a 48x48 greyscale crop of its box (blurred, brightness-normalised, so sensor noise and IR auto-gain
don't matter); a later track of the same family on an overlapping spot whose crop scores SSIM >=
``threshold`` against a remembered one is the same object.

Whole-frame hashes don't work for this: noise, insects and headlights change the frame every second.

numpy and OpenCV only; the pipeline supplies ``crop_fn(bbox) -> RGB array | None`` for the current frame.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

import numpy as np

SIZE = 48


def _prep(rgb: np.ndarray) -> np.ndarray | None:
    import cv2
    if rgb is None or rgb.size == 0 or min(rgb.shape[:2]) < 4:
        return None
    g = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY) if rgb.ndim == 3 else rgb
    g = cv2.resize(g, (SIZE, SIZE), interpolation=cv2.INTER_AREA).astype(np.float32)
    g = cv2.GaussianBlur(g, (5, 5), 1.2)
    s = g.std()
    return (g - g.mean()) / (s if s > 1e-3 else 1.0)


def ssim(a: np.ndarray, b: np.ndarray) -> float:
    """Global SSIM of two prepared (zero-mean, unit-variance) crops: reduces to their correlation."""
    c2 = 1e-4
    cov = float((a * b).mean())
    return (2 * cov + c2) / (float(a.var() + b.var()) + c2)


def _overlap_small(a, b) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    small = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))
    return ix * iy / small if small > 0 else 0.0


@dataclass
class _Seen:
    family: str
    bbox: tuple
    crop: np.ndarray
    t: float


@dataclass
class AppearanceMemory:
    crop_fn: Callable[[tuple], np.ndarray | None]
    threshold: float = 0.8
    min_overlap: float = 0.3       # only compare with remembered objects on an overlapping spot
    window_s: float = 4 * 3600
    max_items: int = 64
    items: list[_Seen] = field(default_factory=list)
    last_score: float = 0.0

    def _crop(self, bbox) -> np.ndarray | None:
        try:
            return _prep(self.crop_fn(bbox))
        except Exception:  # noqa: BLE001  never let this stop detection
            return None

    def remember(self, family: str, bbox, now: float) -> None:
        c = self._crop(bbox)
        if c is not None:
            self.items.append(_Seen(family, tuple(bbox), c, now))
            self.items = self.items[-self.max_items:]

    def matches(self, family: str, bbox, now: float) -> bool:
        self.items = [i for i in self.items if now - i.t <= self.window_s]
        cands = [i for i in self.items if i.family == family and _overlap_small(i.bbox, bbox) >= self.min_overlap]
        self.last_score = 0.0
        if not cands:
            return False
        c = self._crop(bbox)
        if c is None:
            return False
        self.last_score = max(ssim(c, i.crop) for i in cands)
        if self.last_score >= self.threshold:
            for i in cands:            # keep the memory alive while the object sits there
                i.t = now
            return True
        return False
