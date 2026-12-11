"""Event clips: a rolling buffer of the camera's encoded frames, written out from before an event to after it.

Like the original emd design: every camera keeps the last ``pre_s`` seconds of its compressed stream in memory
(starting at a keyframe, nothing decoded). When an event starts, the buffer plus everything that follows is kept
until ``post_s`` after the last event in the clip ends (at most ``max_s``), then muxed to MP4 on disk without
re-encoding. Clips stay on the edge box and are fetched on demand (``edge.clip.<site>.<camera>``), so a box on a
4G SIM sends nothing unless someone watches.

Pure Python apart from ``mux_mp4``, so the buffering rules are unit-tested anywhere.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field

log = logging.getLogger("cvkit_detect.clips")


@dataclass
class ClipConfig:
    enabled: bool = True
    dir: str = "/var/lib/cvkit/clips"
    pre_s: float = 8.0
    post_s: float = 8.0
    max_s: float = 120.0
    max_total_mb: float = 4000.0   # oldest clips are deleted beyond this, across all cameras
    max_age_s: float = 0.0         # and clips older than this (0 = kept until max_total_mb needs the room)


@dataclass
class _Clip:
    started: float
    stop_at: float
    events: list[str]
    frames: list = field(default_factory=list)   # (t, au, key)


class ClipRecorder:
    """Per camera. ``feed`` every encoded frame; ``event_start``/``event_end`` from the tracker."""

    def __init__(self, cfg: ClipConfig, site: str, camera: str, codec: str, on_done=None):
        self.cfg, self.site, self.camera, self.codec = cfg, site, camera, codec
        self.ring: deque = deque()          # (t, au, key) since a keyframe at least pre_s ago
        self.clip: _Clip | None = None
        self.on_done = on_done              # called with the clip's metadata dict after it's written
        self.source = "sub"                 # "main" when fed from the camera's full-resolution stream
        self.lock = threading.Lock()

    def feed(self, now: float, au: bytes, key: bool) -> None:
        with self.lock:
            self.ring.append((now, au, key))
            # drop whole GOPs while the second keyframe is still older than pre_s
            while True:
                keys = [i for i, f in enumerate(self.ring) if f[2]]
                if len(keys) >= 2 and self.ring[keys[1]][0] <= now - self.cfg.pre_s:
                    for _ in range(keys[1]):
                        self.ring.popleft()
                    continue
                break
            if len(self.ring) > 3000:   # no keyframes at all for minutes: don't grow without bound
                self.ring.clear()
            c = self.clip
            if c is not None:
                c.frames.append((now, au, key))
                if now >= c.stop_at or now - c.started >= self.cfg.max_s:
                    self._finish()

    def event_start(self, event_id: str, now: float) -> None:
        with self.lock:
            if self.clip is None:
                start = next((i for i, f in enumerate(self.ring) if f[2]), None)
                frames = list(self.ring)[start:] if start is not None else []
                self.clip = _Clip(started=frames[0][0] if frames else now, stop_at=now + self.cfg.post_s,
                                  events=[event_id], frames=frames)
            else:
                self.clip.events.append(event_id)
                self.clip.stop_at = max(self.clip.stop_at, now + self.cfg.post_s)

    def event_end(self, event_id: str, now: float) -> None:
        with self.lock:
            if self.clip is not None and event_id in self.clip.events:
                self.clip.stop_at = max(self.clip.stop_at, now + self.cfg.post_s)

    def flush(self) -> None:
        with self.lock:
            if self.clip is not None:
                self._finish()

    def _finish(self) -> None:
        c, self.clip = self.clip, None
        if not c or not c.frames:
            return
        d = os.path.join(self.cfg.dir, self.site, self.camera)
        name = time.strftime("%Y%m%dT%H%M%S", time.gmtime(c.started)) + f"_{c.events[0][:8]}"
        meta = {"schema": "cvkit.clip.v1", "site": self.site, "camera": self.camera, "events": c.events,
                "start": c.started, "end": c.frames[-1][0], "frames": len(c.frames), "source": self.source,
                "file": os.path.join(self.site, self.camera, name + ".mp4")}
        threading.Thread(target=self._write, args=(d, name, c, meta), daemon=True, name=f"clip-{self.camera}").start()

    def _write(self, d: str, name: str, c: _Clip, meta: dict) -> None:
        try:
            os.makedirs(d, exist_ok=True)
            path = os.path.join(d, name + ".mp4")
            mux_mp4(path, c.frames, self.codec)
            meta["bytes"] = os.path.getsize(path)
            with open(os.path.join(d, name + ".json"), "w") as f:
                json.dump(meta, f)
            prune(self.cfg.dir, self.cfg.max_total_mb, self.cfg.max_age_s)
            log.info("%s clip %s: %d frames, %.1f s, %.1f MB", self.camera, name, meta["frames"],
                     meta["end"] - meta["start"], meta["bytes"] / 1e6)
            if self.on_done:
                self.on_done(meta)
        except Exception:  # noqa: BLE001  a clip must never take detection down
            log.exception("%s: writing clip %s failed", self.camera, name)


def mux_mp4(path: str, frames: list, codec: str) -> None:
    """Encoded access units (with arrival times) -> MP4, no re-encode. Uses GStreamer appsrc ! parse ! mp4mux."""
    import gi
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    caps = ("video/x-h264,stream-format=byte-stream,alignment=au" if codec == "h264"
            else "video/x-h265,stream-format=byte-stream,alignment=au")
    tmp = path + ".part"
    p = Gst.parse_launch(f'appsrc name=src caps="{caps}" format=time ! {codec}parse ! mp4mux faststart=true ! '
                         f'filesink location="{tmp.replace(chr(92), "/")}"')   # backslash is an escape in gst_parse_launch
    src = p.get_by_name("src")
    p.set_state(Gst.State.PLAYING)
    t0 = frames[0][0]
    for i, (t, au, key) in enumerate(frames):
        b = Gst.Buffer.new_wrapped(au)
        b.pts = b.dts = int((t - t0) * Gst.SECOND)
        nxt = frames[i + 1][0] if i + 1 < len(frames) else t + 0.04
        b.duration = max(1, int((nxt - t) * Gst.SECOND))
        if not key:
            b.set_flags(Gst.BufferFlags.DELTA_UNIT)
        src.emit("push-buffer", b)
    src.emit("end-of-stream")
    msg = p.get_bus().timed_pop_filtered(30 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
    p.set_state(Gst.State.NULL)
    if msg is None or msg.type == Gst.MessageType.ERROR:
        raise RuntimeError(msg.parse_error()[0].message if msg else "mux timed out")
    os.replace(tmp, path)


def prune(root: str, max_total_mb: float, max_age_s: float = 0.0, now: float | None = None) -> None:
    """Delete clips (mp4 + json) older than max_age_s (if set), then the oldest until the folder is under
    max_total_mb. Runs after every clip, over every camera's folder, so a quiet camera's old clips go too."""
    cutoff = (now if now is not None else time.time()) - max_age_s if max_age_s and max_age_s > 0 else None
    files = []
    for d, _, names in os.walk(root):
        for n in names:
            if n.endswith(".mp4"):
                p = os.path.join(d, n)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                files.append((st.st_mtime, st.st_size, p))
    total = sum(s for _, s, _ in files)
    for mtime, size, p in sorted(files):
        if total <= max_total_mb * 1e6 and (cutoff is None or mtime >= cutoff):
            break
        for q in (p, p[:-4] + ".json"):
            try:
                os.remove(q)
            except OSError:
                pass
        total -= size


def list_clips(root: str, site: str, camera: str, since: float = 0) -> list[dict]:
    d = os.path.join(root, site, camera)
    out = []
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return out
    for n in names:
        if n.endswith(".json"):
            try:
                m = json.load(open(os.path.join(d, n)))
            except (OSError, ValueError):
                continue
            if m.get("end", 0) >= since:
                out.append(m)
    return out
