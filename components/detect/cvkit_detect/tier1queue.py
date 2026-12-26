"""Tier 1 work that waits for a slot is kept, not skipped.

When every detection slot is busy, a camera whose gate is open joins a first-come, first-served queue
(Tier1Pool.acquire) and its encoded frames go into a Backlog from the last keyframe on. When it gets a
slot the backlog is replayed faster than real time (``catchup`` frames per incoming frame) until it has
caught up, so motion that happened while it waited is still checked, a little late. A camera whose gate
closes while it waits stays in the queue until its backlog has been checked.

A backlog is bounded by age (``max_s``) and size (``max_bytes``). Past either, whole GOPs are dropped
from the oldest end (a decoder can only start at a keyframe), and the frames are counted as
``dropped``: that is the only way a check is skipped, and the status heartbeat reports it.

Pure Python, no GStreamer, so it is unit-tested on its own. The same interface (put / take / age /
frames) is what a NATS JetStream work queue would implement to share detectors between boxes.
"""

from __future__ import annotations

import bisect
from collections import deque
from dataclasses import dataclass


@dataclass
class Frame:
    au: bytes
    key: bool
    ts: float          # wall time the frame arrived from the camera


class Backlog:
    """Encoded frames waiting for Tier 1, oldest first, always starting at a keyframe."""

    def __init__(self, max_s: float = 20.0, max_bytes: int = 16 << 20):
        self.max_s, self.max_bytes = max_s, max_bytes
        self.q: deque[Frame] = deque()
        self.bytes = 0
        self.dropped = 0        # frames dropped because the backlog was full (checks skipped)
        self.queued = 0         # frames that went through the backlog

    def __len__(self) -> int:
        return len(self.q)

    def __bool__(self) -> bool:
        return bool(self.q)

    def age(self, now: float) -> float:
        return now - self.q[0].ts if self.q else 0.0

    def seed(self, gop: list[tuple[bytes, bool]], now: float) -> None:
        """Start from the frames since the last keyframe, so the decoder can begin straight away."""
        for au, key in gop:
            self.put(au, key, now)

    def put(self, au: bytes, key: bool, now: float) -> None:
        if not self.q and not key:
            return                  # a backlog must start at a keyframe; wait for the next one
        self.q.append(Frame(au, key, now))
        self.bytes += len(au)
        self.queued += 1
        self._trim(now)

    def _trim(self, now: float) -> None:
        while self.q and (self.age(now) > self.max_s or self.bytes > self.max_bytes):
            if not self._drop_gop():
                break

    def _drop_gop(self) -> bool:
        """Drop the oldest GOP. False if it is the only one (keep the newest frames)."""
        nxt = next((i for i, f in enumerate(self.q) if i and f.key), None)
        if nxt is None:
            return False
        for _ in range(nxt):
            f = self.q.popleft()
            self.bytes -= len(f.au)
            self.dropped += 1
        return True

    def take(self, n: int) -> list[Frame]:
        out = []
        while self.q and len(out) < n:
            f = self.q.popleft()
            self.bytes -= len(f.au)
            out.append(f)
        return out

    def clear(self) -> None:
        self.q.clear()
        self.bytes = 0


class CaptureClock:
    """Maps a Tier 1 buffer back to when its frame arrived from the camera.

    Frames pushed into a slot are stamped with the slot's running time at push (appsrc do-timestamp).
    Replayed frames arrive late, so detections are dated by the frame's arrival time instead of the
    moment Tier 1 finished with it."""

    def __init__(self, keep: int = 2000):
        self.rt: list[int] = []
        self.ts: list[float] = []
        self.keep = keep

    def pushed(self, running_time: int, ts: float) -> None:
        if self.rt and running_time < self.rt[-1]:     # new slot session: running times restart
            self.rt.clear(), self.ts.clear()
        self.rt.append(running_time)
        self.ts.append(ts)
        if len(self.rt) > self.keep:
            del self.rt[: len(self.rt) - self.keep]
            del self.ts[: len(self.ts) - self.keep]

    def capture_ts(self, pts: int, default: float) -> float:
        i = bisect.bisect_right(self.rt, pts + 5_000_000) - 1     # 5 ms slack: stamped just after push
        return self.ts[i] if i >= 0 else default

    def reset(self) -> None:
        self.rt.clear(), self.ts.clear()
