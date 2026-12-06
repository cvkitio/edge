"""What each camera's detector saw and decided, for the console's "What happened" timeline.

Kept in memory on the edge for ``window_s`` (default 15 min) and served on request (``edge.debug.<site>.<camera>``),
so it costs no bandwidth until someone looks. Entries:

  gate     the Tier 0 motion gate opened or closed (z score, reason)
  slot     the camera got a Tier 1 (decode + Hailo) slot, gave it back, or had to wait
  frames   one per second while Tier 1 runs: frames inferred, best confidence per label, track ids,
           and detections below the confidence threshold
  track    a track's outcome: became an event, or why not (too short, didn't move, already reported, ...)
  event    an event was published (start/end)
  clip     a clip was written
"""

from __future__ import annotations

import threading
from collections import deque


class DebugLog:
    def __init__(self, window_s: float = 900.0, max_entries: int = 6000):
        self.window_s = window_s
        self.entries: deque = deque(maxlen=max_entries)
        self.lock = threading.Lock()
        self._sec: dict | None = None   # the per-second frames summary being filled

    def add(self, t: float, kind: str, **data) -> None:
        with self.lock:
            self._roll(t)
            self.entries.append({"t": round(t, 3), "kind": kind, **data})

    def frame(self, t: float, dets: list, min_conf: float) -> None:
        """One inferred Tier 1 frame: dets are (track_id, label, confidence)."""
        with self.lock:
            s = int(t)
            if self._sec is None or self._sec["s"] != s:
                self._flush()
                self._sec = {"s": s, "n": 0, "best": {}, "tracks": set(), "low": {}}
            c = self._sec
            c["n"] += 1
            for tid, label, conf in dets:
                if conf >= min_conf:
                    c["best"][label] = max(c["best"].get(label, 0.0), round(conf, 2))
                    c["tracks"].add(tid)
                else:
                    c["low"][label] = max(c["low"].get(label, 0.0), round(conf, 2))

    def since(self, t0: float) -> list[dict]:
        with self.lock:
            self._flush()
            return [e for e in self.entries if e["t"] >= t0]

    def _flush(self) -> None:
        c, self._sec = self._sec, None
        if c and c["n"]:
            self.entries.append({"t": float(c["s"]), "kind": "frames", "n": c["n"], "best": c["best"],
                                 "tracks": sorted(c["tracks"]), "low": c["low"]})

    def _roll(self, t: float) -> None:
        while self.entries and self.entries[0]["t"] < t - self.window_s:
            self.entries.popleft()
        if self._sec and self._sec["s"] != int(t):
            self._flush()
