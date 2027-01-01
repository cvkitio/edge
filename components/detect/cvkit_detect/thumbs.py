"""Still pictures of each camera, on request.

Tier 0 never decodes, so there is no picture lying around to hand out. Each
camera does keep the encoded frames since its last keyframe (to replay into a
Tier 1 slot), so a still costs one software decode of that keyframe: a few ms
for the 720p/XGA streams used here. Nothing is decoded unless someone asks.

Request/reply over core NATS (not stored), which crosses the leaf link:

    edge.thumb.<site>.<camera>    request (payload: optional width, e.g. b"640")
                                  reply: JPEG, headers Cvkit-Ts (keyframe time) and Content-Type;
                                  or an empty body with Cvkit-Error when there is no picture.
"""

from __future__ import annotations

import logging
import threading
import time

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

log = logging.getLogger(__name__)

_lock = threading.Lock()   # one decode at a time: requests are rare and this keeps CPU use flat


def keyframe_jpeg(au: bytes, codec: str, width: int = 640, quality: int = 75, timeout_s: float = 3.0) -> bytes:
    """Decode one keyframe access unit (byte-stream, with parameter sets) to a JPEG ``width`` pixels wide."""
    desc = (f'appsrc name=src format=time caps="video/x-{codec},stream-format=byte-stream,alignment=au" ! '
            f"{codec}parse ! avdec_{codec} ! videoconvert ! videoscale ! "
            f"video/x-raw,width={width},pixel-aspect-ratio=1/1 ! jpegenc quality={quality} ! "
            "appsink name=sink sync=false max-buffers=1")
    with _lock:
        p = Gst.parse_launch(desc)
        try:
            p.set_state(Gst.State.PLAYING)
            src = p.get_by_name("src")
            buf = Gst.Buffer.new_wrapped(au)
            buf.pts = 0
            src.emit("push-buffer", buf)
            src.emit("end-of-stream")
            sample = p.get_by_name("sink").emit("try-pull-sample", int(timeout_s * Gst.SECOND))
            if sample is None:
                raise RuntimeError("decoder gave no frame")
            out = sample.get_buffer()
            ok, info = out.map(Gst.MapFlags.READ)
            if not ok:
                raise RuntimeError("could not map the JPEG")
            try:
                return bytes(info.data)
            finally:
                out.unmap(info)
        finally:
            p.set_state(Gst.State.NULL)


class ThumbCache:
    """Remembers the last JPEG per camera so several viewers of the same keyframe cost one decode."""

    def __init__(self):
        self.last: dict[str, tuple[int, int, bytes]] = {}   # camera -> (id of keyframe bytes, width, jpeg)

    def get(self, camera: str, au: bytes, codec: str, width: int) -> bytes:
        k = (id(au), width)
        hit = self.last.get(camera)
        if hit and hit[:2] == k:
            return hit[2]
        t0 = time.monotonic()
        jpg = keyframe_jpeg(au, codec, width)
        log.debug("%s thumb %dpx %d bytes in %.0f ms", camera, width, len(jpg), (time.monotonic() - t0) * 1000)
        self.last[camera] = (*k, jpg)
        return jpg


def clip_frame_jpeg(path: str, t: float, quality: int = 92, timeout_s: float = 8.0) -> bytes:
    """The frame shown at ``t`` seconds into an MP4 clip, full size, as a JPEG (for a zoom into part of it).
    Accurate seek: decodes from the keyframe before ``t``. One decode at a time, shared with the thumbnails."""
    desc = ("filesrc name=src ! decodebin ! videoconvert ! video/x-raw,format=I420 ! "
            f"jpegenc quality={quality} ! appsink name=sink sync=false max-buffers=1")
    Gst.init(None)      # idempotent; a caller outside the detector (a tool, a test) may not have
    with _lock:
        p = Gst.parse_launch(desc)
        try:
            p.get_by_name("src").set_property("location", path)
            p.set_state(Gst.State.PAUSED)
            if p.get_state(int(timeout_s * Gst.SECOND))[0] == Gst.StateChangeReturn.FAILURE:
                raise RuntimeError("could not open the clip")
            if not p.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE, int(t * Gst.SECOND)):
                raise RuntimeError("could not seek in the clip")
            p.get_state(int(timeout_s * Gst.SECOND))
            sample = p.get_by_name("sink").emit("try-pull-preroll", int(timeout_s * Gst.SECOND))
            if sample is None:
                raise RuntimeError("decoder gave no frame")
            out = sample.get_buffer()
            ok, info = out.map(Gst.MapFlags.READ)
            if not ok:
                raise RuntimeError("could not map the JPEG")
            try:
                return bytes(info.data)
            finally:
                out.unmap(info)
        finally:
            p.set_state(Gst.State.NULL)
