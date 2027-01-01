"""Event clips: a rolling buffer of the camera's encoded frames, written out from before an event to after it.

Like the original emd design: every camera keeps the last ``pre_s`` seconds of its compressed stream in memory
(starting at a keyframe, nothing decoded). When an event starts, the buffer plus everything that follows is kept
until ``post_s`` after the last event in the clip ends (at most ``max_s``), then written to disk without
re-encoding. Clips stay on the edge box and are fetched on demand (``edge.clip.<site>.<camera>``), so a box on a
4G SIM sends nothing unless someone watches.

Renditions: a camera with a ``main_url`` keeps two buffers side by side, the sub-stream ("sub", what detection
uses) and the full-resolution main stream ("main", never decoded here). ``[clips] renditions`` picks what is
written: "both" (the default; "auto" is the same), "sub" (the main stream isn't even opened) or "main" (the main
stream, or the sub-stream if the main one has nothing for this clip). Each clip is written as

    <name>.mp4    progressive MP4 of the best rendition (GStreamer mp4mux): download, frame stepping, older consoles
    <name>.hls/   HLS: fragmented MP4 segments and playlists per rendition (hls.py), for adaptive playback
    <name>.json   metadata (schema cvkit.clip.v1, "hls" lists renditions and segments); written last

Pure Python apart from ``mux_mp4``, so the buffering rules are unit-tested anywhere.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from collections import deque
from dataclasses import dataclass, field

from . import hls

log = logging.getLogger("cvkit_detect.clips")

RENDITIONS = ("auto", "both", "sub", "main")
ORDER = ("sub", "main")         # lowest first


@dataclass
class ClipConfig:
    enabled: bool = True
    dir: str = "/var/lib/cvkit/clips"
    pre_s: float = 8.0
    post_s: float = 8.0
    max_s: float = 120.0
    max_total_mb: float = 4000.0   # oldest clips (mp4 + HLS of every rendition) are deleted beyond this
    max_age_s: float = 0.0         # and clips older than this (0 = kept until max_total_mb needs the room)
    renditions: str = "auto"       # auto | both | sub | main (see the module doc)
    hls: bool = True               # write HLS segments next to the MP4
    segment_s: float = 1.0         # HLS segments: whole GOPs, cut at the first keyframe after this many seconds

    def __post_init__(self):
        if self.renditions not in RENDITIONS:
            raise ValueError(f"[clips] renditions must be one of {', '.join(RENDITIONS)}, not {self.renditions!r}")


@dataclass
class _Clip:
    started: float
    stop_at: float
    events: list[str]
    renditions: dict = field(default_factory=dict)   # rendition -> [(t, au, key)]

    @property
    def frames(self) -> list:
        """The sub-stream's frames (or the only rendition's)."""
        return self.renditions.get("sub") or next(iter(self.renditions.values()), [])


class ClipRecorder:
    """Per camera. ``feed`` every encoded frame of each rendition; ``event_start``/``event_end`` from the tracker.

    codecs: rendition -> codec, e.g. {"sub": "h264", "main": "h265"}; a plain codec string means {"sub": codec}.
    """

    def __init__(self, cfg: ClipConfig, site: str, camera: str, codecs: dict[str, str] | str, on_done=None):
        self.cfg, self.site, self.camera = cfg, site, camera
        self.codecs = {"sub": codecs} if isinstance(codecs, str) else dict(codecs)
        self.rings: dict[str, deque] = {r: deque() for r in self.codecs}   # (t, au, key) from a keyframe >= pre_s ago
        self.clip: _Clip | None = None
        self.on_done = on_done              # called with the clip's metadata dict after it's written
        self.lock = threading.Lock()

    @property
    def ring(self) -> deque:
        return self.rings["sub"] if "sub" in self.rings else next(iter(self.rings.values()))

    def feed(self, now: float, au: bytes, key: bool, rendition: str = "sub") -> None:
        with self.lock:
            ring = self.rings.get(rendition)
            if ring is None:
                return
            ring.append((now, au, key))
            # drop whole GOPs while the second keyframe is still older than pre_s
            while True:
                keys = [i for i, f in enumerate(ring) if f[2]]
                if len(keys) >= 2 and ring[keys[1]][0] <= now - self.cfg.pre_s:
                    for _ in range(keys[1]):
                        ring.popleft()
                    continue
                break
            if len(ring) > 3000:   # no keyframes at all for minutes: don't grow without bound
                ring.clear()
            c = self.clip
            if c is not None:
                fr = c.renditions.setdefault(rendition, [])
                if fr or key:      # a rendition joining late starts at a keyframe
                    fr.append((now, au, key))
                if now >= c.stop_at or now - c.started >= self.cfg.max_s:
                    self._finish()

    def drop(self, rendition: str) -> None:
        """A stream went away (the main stream failed): forget its buffer, so a later clip can't use stale frames.
        The clip being recorded keeps what it has (written if it covers enough, see _pick)."""
        with self.lock:
            if rendition in self.rings:
                self.rings[rendition].clear()

    def event_start(self, event_id: str, now: float) -> None:
        with self.lock:
            if self.clip is None:
                rend = {}
                for r, ring in self.rings.items():
                    start = next((i for i, f in enumerate(ring) if f[2]), None)
                    rend[r] = list(ring)[start:] if start is not None else []
                firsts = [fr[0][0] for fr in rend.values() if fr]
                self.clip = _Clip(started=min(firsts) if firsts else now, stop_at=now + self.cfg.post_s,
                                  events=[event_id], renditions=rend)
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
        rend = pick(c.renditions, self.cfg.renditions) if c else {}
        if not rend:
            return
        d = os.path.join(self.cfg.dir, self.site, self.camera)
        name = time.strftime("%Y%m%dT%H%M%S", time.gmtime(c.started)) + f"_{c.events[0][:8]}"
        top = [r for r in ORDER if r in rend][-1]          # the progressive MP4: the best rendition there is
        frames = rend[top]
        meta = {"schema": "cvkit.clip.v1", "site": self.site, "camera": self.camera, "events": c.events,
                "start": frames[0][0], "end": frames[-1][0], "frames": len(frames), "source": top,
                "file": os.path.join(self.site, self.camera, name + ".mp4")}
        threading.Thread(target=self._write, args=(d, name, rend, top, meta), daemon=True,
                         name=f"clip-{self.camera}").start()

    def _write(self, d: str, name: str, rend: dict, top: str, meta: dict) -> None:
        try:
            os.makedirs(d, exist_ok=True)
            path = os.path.join(d, name + ".mp4")
            try:
                mux_mp4(path, rend[top], self.codecs[top])
                meta["bytes"] = os.path.getsize(path)
            except Exception:  # noqa: BLE001  HLS can still be written
                if not self.cfg.hls:
                    raise
                log.exception("%s: progressive MP4 of clip %s failed; HLS only", self.camera, name)
            if self.cfg.hls:
                try:
                    h = hls.write_clip_hls(os.path.join(d, name + ".hls"),
                                           {r: (fr, self.codecs[r]) for r, fr in rend.items()}, self.cfg.segment_s)
                    meta["hls"] = {"dir": os.path.join(self.site, self.camera, name + ".hls"), **h}
                    meta["hls_bytes"] = sum(r["init_bytes"] + sum(s["bytes"] for s in r["segments"])
                                            for r in h["renditions"])
                except Exception:  # noqa: BLE001  the MP4 is still there
                    log.exception("%s: HLS of clip %s failed", self.camera, name)
            if "bytes" not in meta and "hls" not in meta:
                return
            with open(os.path.join(d, name + ".json.part"), "w") as f:
                json.dump(meta, f)
            os.replace(os.path.join(d, name + ".json.part"), os.path.join(d, name + ".json"))
            prune(self.cfg.dir, self.cfg.max_total_mb, self.cfg.max_age_s)
            log.info("%s clip %s: %d frames, %.1f s, %.1f MB mp4 + %.1f MB HLS (%s)", self.camera, name,
                     meta["frames"], meta["end"] - meta["start"], meta.get("bytes", 0) / 1e6,
                     meta.get("hls_bytes", 0) / 1e6, "+".join(r for r in ORDER if r in rend))
            if self.on_done:
                self.on_done(meta)
        except Exception:  # noqa: BLE001  a clip must never take detection down
            log.exception("%s: writing clip %s failed", self.camera, name)


def pick(renditions: dict[str, list], want: str) -> dict[str, list]:
    """Which renditions of a finished clip to write. One that is empty, doesn't start at a keyframe, or covers
    under half the time of the other (the main stream failed mid-clip) is left out."""
    ok = {r: fr for r, fr in renditions.items() if fr and fr[0][2]}
    span = {r: fr[-1][0] - fr[0][0] for r, fr in ok.items()}
    longest = max(span.values(), default=0)
    ok = {r: fr for r, fr in ok.items() if span[r] >= 0.5 * longest}
    if want == "sub":
        return {r: fr for r, fr in ok.items() if r == "sub"}
    if want == "main":
        return {"main": ok["main"]} if "main" in ok else {r: fr for r, fr in ok.items() if r == "sub"}
    return ok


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


def _tree_size(p: str) -> int:
    total = 0
    for d, _, names in os.walk(p):
        for n in names:
            try:
                total += os.path.getsize(os.path.join(d, n))
            except OSError:
                pass
    return total


def prune(root: str, max_total_mb: float, max_age_s: float = 0.0, now: float | None = None) -> None:
    """Delete clips (mp4, HLS folder and json together) older than max_age_s (if set), then the oldest until the
    folder is under max_total_mb. Runs after every clip, over every camera's folder, so a quiet camera's old clips
    go too."""
    cutoff = (now if now is not None else time.time()) - max_age_s if max_age_s and max_age_s > 0 else None
    clips: dict[str, list] = {}     # path without extension -> [mtime, bytes]
    for d, dirs, names in os.walk(root):
        for n in list(dirs):
            if n.endswith((".hls", ".hls.part")):
                dirs.remove(n)       # sized as a whole below, not walked file by file here
                p = os.path.join(d, n)
                stem = p[:-len(".hls.part")] if n.endswith(".part") else p[:-4]
                c = clips.setdefault(stem, [0.0, 0])
                try:
                    c[0] = max(c[0], os.stat(p).st_mtime)
                except OSError:
                    continue
                c[1] += _tree_size(p)
        for n in names:
            if n.endswith((".mp4", ".json")):
                p = os.path.join(d, n)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                c = clips.setdefault(p.rsplit(".", 1)[0], [0.0, 0])
                c[0] = max(c[0], st.st_mtime)
                c[1] += st.st_size
    total = sum(s for _, s in clips.values())
    for stem, (mtime, size) in sorted(clips.items(), key=lambda kv: kv[1][0]):
        if total <= max_total_mb * 1e6 and (cutoff is None or mtime >= cutoff):
            break
        for q in (stem + ".json", stem + ".mp4"):      # the json first: a listed clip always has its files
            try:
                os.remove(q)
            except OSError:
                pass
        shutil.rmtree(stem + ".hls", ignore_errors=True)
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
                with open(os.path.join(d, n)) as f:
                    m = json.load(f)
            except (OSError, ValueError):
                continue
            if m.get("end", 0) >= since:
                out.append(m)
    return out


HLS_FILE = ("init.mp4", ".m4s", ".m3u8")


def resolve_clip_file(root: str, site: str, camera: str, rel: str) -> str | None:
    """The path of a clip file a request names, or None. Only a camera's own progressive MP4s
    (<site>/<camera>/<name>.mp4) and the files of its HLS folders (<site>/<camera>/<name>.hls/[<rendition>/]
    init.mp4, *.m4s, *.m3u8) are served: nothing outside that camera's folder, no json, no part files."""
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        return None
    root = os.path.realpath(root)
    cam_dir = os.path.join(root, site, camera)
    path = os.path.realpath(os.path.join(root, rel))
    if not path.startswith(cam_dir + os.sep) or not os.path.isfile(path):
        return None
    parts = os.path.relpath(path, cam_dir).split(os.sep)
    if len(parts) == 1:
        return path if parts[0].endswith(".mp4") else None
    if not parts[0].endswith(".hls") or len(parts) > 3:
        return None
    return path if parts[-1].endswith(HLS_FILE) else None
