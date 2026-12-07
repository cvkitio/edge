"""Turn per-frame tracked detections into a small number of events.

The Hailo tracker gives every object a stable track id across frames. A raw
detection stream is far too chatty to publish (15 fps x N objects), so this
module keeps one record per track and emits:

- ``start`` once a track of an interesting label has been seen for
  ``min_frames`` frames (filters single-frame false positives), and
- ``end`` once that track has not been seen for ``lost_after_s`` seconds,
  carrying the duration and the best confidence seen.

A track must also have *moved* (its box centre travelled ``min_move`` of the
frame since it was first seen) before it starts an event. A fire extinguisher
YOLO calls a person, or a parked forklift, never moves, so it never becomes an
event however long it is detected.

A parked car or a stack of crates still jitters a few percent from frame to frame, and the
Hailo tracker hands out new track ids whenever a camera gets a detection slot back, so the
same still object would come back as a new event every few minutes. The tracker therefore
remembers objects it reported (label family and box) for ``repeat_window_s``: a new track on a
remembered box is the same object and stays silent, unless it really moves away, e.g. the car
drives off. "On a remembered box" means IoU >= ``repeat_iou`` or, so that a partial box (a bumper in
infrared) or a box straddling two parked cars still matches, intersection over the *smaller* box >=
``repeat_overlap``. The check runs when the track first appears and again when it is about to become
an event. "Moved away" needs both a centre shift of ``repeat_move`` and the box to have left the
remembered spot, so a detector that re-boxes two adjacent cars doesn't count as one driving off.

Optionally an ``appearance`` check (see ``appearance.py``) compares the image inside the box with
what was there when the object was reported (SSIM on a small blurred crop): a track that looks the
same as a remembered object on an overlapping spot also stays silent.

Nothing here touches GStreamer, Hailo or NATS, so it can be unit-tested on any
machine. Time is passed in explicitly for the same reason.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Callable
from datetime import datetime, timezone

SCHEMA = "cvkit.detect.v1"


@dataclass(frozen=True)
class Detection:
    """One tracked object in one frame. bbox is normalised (x0, y0, x1, y1)."""

    track_id: int
    label: str
    confidence: float
    bbox: tuple[float, float, float, float]


@dataclass
class _Track:
    track_id: int
    label: str
    first_seen: float
    last_seen: float
    frames: int = 1
    max_confidence: float = 0.0
    best_bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    event_id: str | None = None  # set once a start event has been emitted
    origin: tuple[float, float] = (0.0, 0.0)  # box centre when first seen
    moved: float = 0.0  # furthest the centre has been from origin (normalised)
    last_moved: float = -1e18  # last time it moved min_move within the past window_s
    hist: list = field(default_factory=list)  # (t, cx, cy) over the last window_s
    seen_before: bool = False  # overlaps an object reported recently: silent unless it really moves
    memory_box: tuple | None = None  # the remembered box it matched
    first_bbox: tuple | None = None  # its box when first seen (did it arrive from elsewhere?)
    improved: bool = False  # its best confidence went up this frame (the pipeline keeps that frame)
    last_bbox: tuple | None = None  # its box in the latest frame


def _centre(b: tuple[float, float, float, float]) -> tuple[float, float]:
    return ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)


FAMILY = {"car": "vehicle", "truck": "vehicle", "bus": "vehicle", "motorcycle": "vehicle"}


def _family(label: str) -> str:
    return FAMILY.get(label, label)


def _overlap_small(a, b) -> float:
    """Intersection over the smaller box: 1.0 when one box sits inside the other."""
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    small = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))
    return ix * iy / small if small > 0 else 0.0


def _iou(a, b) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


@dataclass
class EventPolicy:
    labels: frozenset[str] = frozenset({"person", "car", "truck", "bus", "motorcycle", "bicycle", "dog", "cat"})
    min_confidence: float = 0.5
    min_frames: int = 5
    lost_after_s: float = 3.0
    min_move: float = 0.02  # centre displacement (fraction of frame) before a track counts; 0 disables
    move_window_s: float = 2.0  # "still moving" means min_move within this window
    repeat_iou: float = 0.5  # a new track this much on a recently reported box (same family) is the same object
    repeat_window_s: float = 4 * 3600  # how long a reported object is remembered after it was last seen
    repeat_move: float = 0.08  # a remembered object that moves this far (centre, fraction of frame) is news again
    repeat_overlap: float = 0.7  # ...or intersection over the smaller box this much (partial / straddling boxes)
    repeat_recheck: bool = True   # re-check memory before an event, and "moved away" must leave the spot
    appearance_ssim: float = 0.8  # same-looking crop on an overlapping spot = same object (0 disables; pipeline only)


@dataclass
class Event:
    kind: str  # "start" | "end"
    event_id: str
    track_id: int
    label: str
    confidence: float
    max_confidence: float
    bbox: tuple[float, float, float, float]
    frames: int
    first_seen: float
    last_seen: float
    want_snapshot: bool = False
    mv: dict | None = None   # motion-vector scores of the box (shadow; see motionvectors.py)

    def to_dict(self, *, site: str, camera: str, edge: str, model: str) -> dict:
        def iso(t: float) -> str:
            return datetime.fromtimestamp(t, tz=timezone.utc).isoformat(timespec="milliseconds")

        return {
            "schema": SCHEMA,
            "event_id": self.event_id,
            "kind": self.kind,
            "site": site,
            "camera": camera,
            "edge": edge,
            "model": model,
            "ts": iso(self.last_seen if self.kind == "end" else self.first_seen),
            "first_seen": iso(self.first_seen),
            "last_seen": iso(self.last_seen),
            "duration_s": round(self.last_seen - self.first_seen, 3),
            "track_id": self.track_id,
            "label": self.label,
            "confidence": round(self.confidence, 3),
            "max_confidence": round(self.max_confidence, 3),
            "bbox": [round(v, 4) for v in self.bbox],
            "frames": self.frames,
            **({"mv": self.mv} if self.mv is not None else {}),
        }


@dataclass
class EventTracker:
    """Per-camera state machine. Call ``update`` once per inferred frame."""

    policy: EventPolicy = field(default_factory=EventPolicy)
    _tracks: dict[int, _Track] = field(default_factory=dict)
    _known: list = field(default_factory=list)  # [family, bbox, last_seen] of objects already reported
    on_note: Callable | None = None  # on_note(now, track_id, label, outcome): why a track did or didn't become an event
    appearance: object | None = None  # optional: .matches(family, bbox, now) -> bool and .remember(family, bbox, now)

    def _note(self, now: float, t: "_Track", outcome: str) -> None:
        if self.on_note:
            self.on_note(now, t.track_id, t.label, outcome)

    def _why_not(self, t: "_Track") -> str:
        p = self.policy
        if t.seen_before:
            return "stayed where an object was already reported (not a new event)"
        if t.frames < p.min_frames:
            return f"seen in {t.frames} frame(s), needs {p.min_frames}"
        if t.moved < p.min_move:
            return f"didn't move ({t.moved:.3f} of the frame, needs {p.min_move})"
        return "ended before qualifying"

    def _remember(self, t: _Track) -> None:
        fam, box = _family(t.label), t.best_bbox
        for k in self._known:
            if k[0] == fam and _iou(k[1], box) >= self.policy.repeat_iou:
                k[1], k[2] = box, max(k[2], t.last_seen)
                return
        self._known.append([fam, box, t.last_seen])

    def _same_spot(self, a, b) -> bool:
        p = self.policy
        return _iou(a, b) >= p.repeat_iou or (p.repeat_overlap > 0 and _overlap_small(a, b) >= p.repeat_overlap)

    def _seen_before(self, now: float, label: str, bbox, exclude: "_Track | None" = None):
        """The remembered box this one sits on (same family), or None."""
        p = self.policy
        self._known = [k for k in self._known if now - k[2] <= p.repeat_window_s]
        fam = _family(label)
        hit = next((k[1] for k in self._known if k[0] == fam and self._same_spot(k[1], bbox)), None)
        if hit is None and p.repeat_recheck:
            # an object already reported (or silenced) whose track is still live counts too: two tracks on
            # one parked car at once are one object
            hit = next((t.best_bbox for t in self._tracks.values()
                        if t is not exclude and (t.event_id or t.seen_before) and _family(t.label) == fam
                        and self._same_spot(t.best_bbox, bbox)), None)
        return hit

    def update(self, now: float, detections: list[Detection]) -> list[Event]:
        events: list[Event] = []
        p = self.policy

        for d in detections:
            if d.label not in p.labels or d.confidence < p.min_confidence:
                continue
            t = self._tracks.get(d.track_id)
            if t is None or t.label != d.label:
                # New track, or the tracker re-used an id for a different class.
                if t is not None and t.event_id:
                    events.append(self._end(t))
                t = _Track(d.track_id, d.label, first_seen=now, last_seen=now, frames=0,
                           origin=_centre(d.bbox), first_bbox=d.bbox)
                mem = self._seen_before(now, d.label, d.bbox) if p.repeat_iou > 0 else None
                t.seen_before, t.memory_box = mem is not None, mem
                self._tracks[d.track_id] = t
                if t.seen_before:
                    self._note(now, t, "matches an object reported earlier: silent unless it moves")
            t.last_seen = now
            t.frames += 1
            t.last_bbox = d.bbox
            cx, cy = _centre(d.bbox)
            dist = ((cx - t.origin[0]) ** 2 + (cy - t.origin[1]) ** 2) ** 0.5
            t.moved = max(t.moved, dist)
            t.hist.append((now, cx, cy))
            while t.hist and now - t.hist[0][0] > p.move_window_s:
                t.hist.pop(0)
            _, hx, hy = t.hist[0]
            if ((cx - hx) ** 2 + (cy - hy) ** 2) ** 0.5 >= p.min_move and (not t.seen_before or t.moved >= p.repeat_move):
                t.last_moved = now
            if d.confidence >= t.max_confidence:
                t.max_confidence = d.confidence
                t.best_bbox = d.bbox
                t.improved = True
            if t.seen_before and t.moved >= p.repeat_move and not (
                    p.repeat_recheck and self._seen_before(now, d.label, d.bbox, exclude=t) is not None):
                t.seen_before = False      # it left its old spot: that's news again
                self._note(now, t, "moved away from the remembered spot: counts again")
            if t.seen_before:
                t.best_bbox = d.bbox       # keep the memory fresh while it sits there
                continue
            if t.event_id is None and t.frames >= p.min_frames and t.moved >= p.min_move:
                # Last check before it becomes news: its first box may have been partial (infrared, a car
                # half out of view), so look again with the current box, and at what the box contains.
                if p.repeat_recheck and p.repeat_iou > 0:
                    mem = self._seen_before(now, d.label, d.bbox, exclude=t)
                    # silent if it sits on a known object *and* started there (a re-boxed parked car), not
                    # if it drove in from elsewhere (a new car parking where another was)
                    if mem is not None and _overlap_small(mem, t.first_bbox or d.bbox) >= 0.3:
                        t.seen_before, t.memory_box = True, mem
                        t.best_bbox = d.bbox
                        self._note(now, t, "sits on an object reported earlier (checked again before the event)")
                        continue
                if self.appearance is not None and self.appearance.matches(_family(d.label), d.bbox, now):
                    t.seen_before, t.memory_box = True, d.bbox
                    t.best_bbox = d.bbox
                    self._note(now, t, "looks the same as an object reported earlier here (appearance)")
                    continue
                t.event_id = str(uuid.uuid4())
                if self.appearance is not None:
                    self.appearance.remember(_family(d.label), d.bbox, now)
                self._note(now, t, "event")
                events.append(
                    Event("start", t.event_id, t.track_id, t.label, d.confidence, t.max_confidence,
                          d.bbox, t.frames, t.first_seen, now, want_snapshot=True)
                )

        for tid in [tid for tid, t in self._tracks.items() if now - t.last_seen > p.lost_after_s]:
            t = self._tracks.pop(tid)
            if t.event_id or t.seen_before:
                self._remember(t)
            if t.event_id:
                events.append(self._end(t))
            else:
                self._note(now, t, "no event: " + self._why_not(t))
        return events

    def live_boxes(self) -> list[tuple[str, tuple]]:
        """(event id, latest box) of every track that has been reported and is still being seen."""
        return [(t.event_id, t.last_bbox) for t in self._tracks.values() if t.event_id and t.last_bbox]

    def take_improved(self) -> list[str]:
        """Event ids whose track reached a new best confidence since the last call (for the best snapshot)."""
        out = []
        for t in self._tracks.values():
            if t.improved and t.event_id:
                out.append(t.event_id)
            t.improved = False
        return out

    def moving(self, now: float) -> bool:
        """True if any track moved within the last move_window_s (keeps the Tier 0 gate open).

        A car that parks stops counting a couple of seconds later, so it cannot
        hold the Hailo forever.
        """
        return any(now - t.last_moved <= self.policy.move_window_s for t in self._tracks.values())

    def flush(self) -> list[Event]:
        """End every open event, e.g. on shutdown or stream loss."""
        events = [self._end(t) for t in self._tracks.values() if t.event_id]
        for t in self._tracks.values():
            if t.event_id or t.seen_before:
                self._remember(t)
        self._tracks.clear()
        return events

    @staticmethod
    def _end(t: _Track) -> Event:
        return Event("end", t.event_id or "", t.track_id, t.label, t.max_confidence, t.max_confidence,
                     t.best_bbox, t.frames, t.first_seen, t.last_seen)
