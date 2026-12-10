"""How many detections run at once, and how long each waits: the numbers that show where Tier 1 runs out.

Every camera whose motion gate is open needs a detection slot; the slots share one model, whose run() is
serialised (one frame at a time). So the limits are, in order:

- slots: cameras queue when every slot is held (``Occupancy``: average and peak slots busy, peak waiting);
- the model: frames queue on its lock (``InferStats``: runs per second, inference time, lock wait).

``model busy`` = runs/s x inference time. Near 100% the model is the bottleneck and adding slots won't help;
lock wait grows with every extra concurrent camera. These are sampled into the edge heartbeat
(``edge.status``) and drawn over time on the console's Health page.

Pure Python (no GStreamer), so the arithmetic is unit-tested on any machine.
"""

from __future__ import annotations

import math
import threading
import time


class Occupancy:
    """Time-weighted slots busy and cameras waiting between two ``take()`` calls."""

    def __init__(self, now: float | None = None):
        self.lock = threading.Lock()
        now = time.time() if now is None else now
        self.busy = self.waiting = 0
        self._t = self._t0 = now
        self._busy_s = 0.0
        self._peak_busy = self._peak_waiting = 0

    def change(self, busy: int, waiting: int, now: float | None = None) -> None:
        """Call after anything that changes how many slots are held or cameras queue."""
        now = time.time() if now is None else now
        with self.lock:
            self._busy_s += self.busy * max(0.0, now - self._t)
            self._t = now
            self.busy, self.waiting = busy, waiting
            self._peak_busy = max(self._peak_busy, busy)
            self._peak_waiting = max(self._peak_waiting, waiting)

    def take(self, now: float | None = None) -> dict:
        """Average/peak since the last take, then start a new window (the current state carries over)."""
        now = time.time() if now is None else now
        with self.lock:
            self._busy_s += self.busy * max(0.0, now - self._t)
            span = max(now - self._t0, 1e-9)
            out = {"busy_avg": round(self._busy_s / span, 2), "busy_peak": self._peak_busy,
                   "waiting_peak": self._peak_waiting}
            self._t = self._t0 = now
            self._busy_s = 0.0
            self._peak_busy, self._peak_waiting = self.busy, self.waiting
            return out


class InferStats:
    """Model runs: how many, how long each took, and how long each waited for the model's lock."""

    def __init__(self, now: float | None = None, keep: int = 4096):
        self.lock = threading.Lock()
        self.keep = keep
        self._t0 = time.time() if now is None else now
        self._runs: list[float] = []
        self._waits: list[float] = []
        self._n = 0
        self._inflight = self._peak_inflight = 0

    def start(self) -> None:
        """A frame asks the model (before waiting for its lock): counts frames in flight at once."""
        with self.lock:
            self._inflight += 1
            self._peak_inflight = max(self._peak_inflight, self._inflight)

    def record(self, wait_s: float, run_s: float) -> None:
        with self.lock:
            self._inflight = max(0, self._inflight - 1)
            self._n += 1
            if len(self._runs) < self.keep:     # a sample is enough for the percentiles on a busy box
                self._runs.append(run_s)
                self._waits.append(wait_s)

    def take(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        with self.lock:
            runs, waits, n, span = self._runs, self._waits, self._n, max(now - self._t0, 1e-9)
            peak = self._peak_inflight
            self._runs, self._waits, self._n, self._t0 = [], [], 0, now
            self._peak_inflight = self._inflight
        if not n:
            return {"runs_per_s": 0.0, "infer_ms": None, "infer_p95_ms": None, "wait_ms": None,
                    "wait_p95_ms": None, "inflight_peak": peak, "model_busy": 0.0}
        infer = sum(runs) / len(runs)
        return {"runs_per_s": round(n / span, 2),
                "infer_ms": round(infer * 1000, 1), "infer_p95_ms": round(pct(runs, 95) * 1000, 1),
                "wait_ms": round(sum(waits) / len(waits) * 1000, 1), "wait_p95_ms": round(pct(waits, 95) * 1000, 1),
                "inflight_peak": peak,
                # share of the window the (serialised) model spent running: 1.0 = saturated
                "model_busy": round(min(1.0, n / span * infer), 3)}


def pct(xs: list[float], p: float) -> float:
    """Nearest-rank percentile (no numpy needed)."""
    s = sorted(xs)
    return s[min(len(s) - 1, max(0, math.ceil(p / 100 * len(s)) - 1))]


INFER = InferStats()   # the process-wide model (one shared detector for all slots)
