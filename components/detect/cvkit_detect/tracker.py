"""A small IoU tracker for backends without hailotracker: gives detections stable track ids.

Same behaviour as the hailotracker settings in the Hailo pipeline (keep-new-frames=3, keep-lost-frames=10):
a new box is matched to the existing track of the same label with the highest IoU (greedy, best pairs
first); unmatched boxes start new tracks; a track unseen for `lost_frames` frames is dropped. Box motion
is handled by matching against each track's last box, which is enough at 10 fps for people and vehicles.

The event logic (events.EventTracker) does the rest: minimum frames, movement, still-object memory.
"""

from __future__ import annotations

from dataclasses import dataclass

from .detectors import RawDetection
from .events import Detection


def iou(a, b) -> float:
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


@dataclass
class _Track:
    id: int
    label: str
    box: tuple[float, float, float, float]
    lost: int = 0


class IoUTracker:
    def __init__(self, iou_threshold: float = 0.3, lost_frames: int = 10):
        self.iou_threshold, self.lost_frames = iou_threshold, lost_frames
        self.tracks: list[_Track] = []
        self._next = 1

    def reset(self) -> None:
        """A new camera took the slot: nothing carries over."""
        self.tracks.clear()

    def update(self, dets: list[RawDetection]) -> list[Detection]:
        pairs = sorted(((iou(t.box, d.box), ti, di) for ti, t in enumerate(self.tracks)
                        for di, d in enumerate(dets) if t.label == d.label), reverse=True)
        t_used, d_used, out = set(), set(), {}
        for score, ti, di in pairs:
            if score < self.iou_threshold:
                break
            if ti in t_used or di in d_used:
                continue
            t_used.add(ti)
            d_used.add(di)
            t = self.tracks[ti]
            t.box, t.lost = dets[di].box, 0
            out[di] = t.id
        for ti, t in enumerate(self.tracks):
            if ti not in t_used:
                t.lost += 1
        self.tracks = [t for t in self.tracks if t.lost <= self.lost_frames]
        for di, d in enumerate(dets):
            if di not in d_used:
                self.tracks.append(_Track(self._next, d.label, d.box))
                out[di] = self._next
                self._next += 1
        return [Detection(out[i], d.label, d.confidence, d.box) for i, d in enumerate(dets)]
