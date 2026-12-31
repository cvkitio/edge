"""Per camera: Tier 0 watches the compressed stream; Tier 1 decodes and runs YOLO only on motion.

    Tier 0 (always on, no decode)                     Tier 1 (only while the gate is open)
    rtspsrc ! depay ! parse ! appsink  ──AUs──▶ gate ──▶ appsrc ! parse ! decode ! letterbox 640
         │ per AU: bytes + keyframe flag          │           ! detector (hailonet+hailotracker, or appsink ->
         │                                        │             ONNX Runtime + IoUTracker; see detectors/)
         └──▶ emd inspector (motion.py) ──────────┘           ! appsink ──▶ EventTracker
                                                                   │ moving tracks keep the gate open
                                                                   ▼
                                                              events + snapshots

Tier 0 costs a few microseconds per frame, so it runs on every camera all the
time. Tier 1 is a small shared pool of decode+Hailo pipelines ("slots", sized
to what the Hailo can process, not to the number of cameras): when a camera's
gate opens it borrows a slot, the encoded frames since its last keyframe are
replayed so the decoder can start straight away (ask the camera for a short
keyframe interval, e.g. Axis videokeyframeinterval=10 at 10 fps), and live
frames follow until the gate closes and the slot goes back to the pool. If
every slot is busy the camera queues (first come, first served) and keeps its
encoded frames in a bounded backlog, replayed faster than real time once it
gets a slot, so nothing is skipped unless the backlog overflows (tier1queue.py);
a camera that has held a slot for slot_max_s yields it to a waiting one. A closed gate costs no decode and no
Hailo time, and a camera costs only its Tier 0 ingest.

Battery cameras (mode = "wake", see wake.py) have no always-on Tier 0: the ingest pipeline is built only
for a wake window (a schedule, the camera's own motion alert or a console request), every frame of the
window goes to Tier 1 (the gate is bypassed: a few seconds of frames give it no baseline to learn), and
the pipeline is torn down afterwards so the camera can sleep.

Gate modes: "on" gates Tier 1; "shadow" computes and reports the gate but feeds
Tier 1 everything (for tuning against what YOLO sees); "off" ignores it.

Frames are letterboxed into the network's 640x640 input (videoscale keeps the
aspect ratio, which is what YOLO was trained on); geometry.unletterbox maps
boxes back onto the original frame and snapshots crop the padding off. Every
hailonet shares vdevice-group-id=1, so all cameras time-share the one Hailo
through HailoRT's scheduler.

Threads: each camera's Tier 0 appsink callback runs on its ingest streaming
thread and pushes into its slot's appsrc; each slot's appsink callback runs on
that slot's streaming thread and hands detections to the owning camera. A
slot drops frames timestamped before the current owner's first frame, so
frames still in flight from the previous owner are never misattributed. The
EventTracker is touched from both sides, so each camera has a lock; the pool
has its own. Results go to asyncio with call_soon_threadsafe.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

import cv2
import gi
import numpy as np

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

from .appearance import AppearanceMemory  # noqa: E402
from .motionvectors import MotionVectorProbe  # noqa: E402
from .clips import ClipRecorder  # noqa: E402
from .config import Camera, Config  # noqa: E402
from .debuglog import DebugLog  # noqa: E402
from .detectors import Detector, make_detector  # noqa: E402
from .events import Detection, Event, EventTracker  # noqa: E402
from .geometry import NET_H, NET_W, letterbox_geometry, unletterbox  # noqa: E402
from .motion import MotionGate  # noqa: E402
from .tier1queue import Backlog, CaptureClock  # noqa: E402
from .concurrency import Occupancy  # noqa: E402
from .tracker import IoUTracker  # noqa: E402
from .wake import WakeScheduler  # noqa: E402

hailo = None   # TAPPAS bindings, imported only for backend "hailo" so other machines don't need them
_detector: Detector | None = None
_detector_lock = threading.Lock()


def detector_for(cfg: Config) -> Detector | None:
    """The shared in-process detector (one model instance for all slots), or None for hailo."""
    global _detector, hailo
    if cfg.backend == "hailo":
        if hailo is None:
            import hailo as _h
            hailo = _h
        return None
    with _detector_lock:
        if _detector is None:
            _detector = make_detector(cfg.backend, model=cfg.onnx_model, format=cfg.onnx_format,
                                      providers=cfg.onnx_providers, score_threshold=cfg.nms_score_threshold,
                                      threads=cfg.onnx_threads)
        return _detector


def net_size(cfg: Config) -> tuple[int, int]:
    d = detector_for(cfg)
    return d.input_size if d is not None else (NET_W, NET_H)

log = logging.getLogger(__name__)

# Pipelines whose set_state(NULL) never returned. Their threads still hold the
# Hailo, so the process must exit without joining them (see __main__.main).
abandoned = 0


@dataclass
class Result:
    camera: str
    events: list[Event] = field(default_factory=list)
    snapshots: dict[str, bytes] = field(default_factory=dict)  # event_id -> JPEG
    motion: list[dict] = field(default_factory=list)  # Tier 0 gate open/close
    clips: list[dict] = field(default_factory=list)  # clips written (metadata)


@dataclass
class CameraStats:
    frames: int = 0          # Tier 0: encoded frames seen
    tier1_frames: int = 0    # frames through the Hailo
    detections: int = 0
    events: int = 0
    restarts: int = 0
    last_frame: float = 0.0
    source_size: tuple[int, int] | None = None
    state: str = "starting"
    last_error: str = ""
    bytes_in: int = 0


def _caps(codec: str) -> str:
    return f"video/x-{codec},stream-format=byte-stream,alignment=au"


def ingest_description(cam: Camera) -> str:
    parse = f"{cam.codec}parse config-interval=-1 ! {_caps(cam.codec)}"
    if cam.is_file:
        demux = "matroskademux" if cam.url.endswith((".mkv", ".webm")) else "qtdemux"
        # sync=true paces the file to real time; nothing downstream can stall it.
        # Forward slashes: gst_parse_launch treats a backslash as an escape (C:\clips\a.mp4 on Windows).
        return (f'filesrc location="{cam.url.replace(chr(92), "/")}" ! {demux} ! {parse} ! '
                "appsink name=ingest emit-signals=true sync=true max-buffers=30 drop=false")
    return (f'rtspsrc location="{cam.url}" protocols=tcp latency=200 ! rtp{cam.codec}depay ! {parse} ! '
            "appsink name=ingest emit-signals=true sync=false max-buffers=30 drop=false")


def main_description(cam: Camera) -> str:
    """The camera's full-resolution stream, compressed only: it feeds the clip buffer and is never decoded here."""
    codec = cam.main_codec or cam.codec
    return (f'rtspsrc location="{cam.main_url}" protocols=tcp latency=200 ! rtp{codec}depay ! '
            f'{codec}parse config-interval=-1 ! {_caps(codec)} ! '
            "appsink name=main emit-signals=true sync=false max-buffers=60 drop=true")


def tier1_description(cfg: Config, codec: str, fps: int, net: tuple[int, int] = (NET_W, NET_H)) -> str:
    """decode -> letterbox -> detector. decodebin picks the best decoder the machine has (vtdec on a Mac,
    nvh264dec, vah264dec, d3d11h264dec, v4l2 on a Pi) by rank, so nothing here is platform-specific."""
    head = (
        f'appsrc name=src is-live=true format=time do-timestamp=true caps="{_caps(codec)}" '
        "max-bytes=8000000 block=false ! "
        f"{codec}parse ! decodebin ! videoconvert name=conv ! "
        # A file plays at its own rate; drop down to the configured fps.
        f"videorate drop-only=true max-rate={max(1, round(fps * cfg.tier1_catchup))} ! "
        f"videoscale ! video/x-raw,format=RGB,width={net[0]},height={net[1]},pixel-aspect-ratio=1/1 ! "
        "queue leaky=downstream max-size-buffers=3 ! "
    )
    if cfg.backend == "hailo":
        return head + (
            f'hailonet hef-path="{cfg.hef}" batch-size=1 vdevice-group-id=1 force-writable=true '
            f"nms-score-threshold={cfg.nms_score_threshold} ! "
            "queue leaky=no max-size-buffers=3 ! "
            f'hailofilter so-path="{cfg.postprocess_so}" function-name={cfg.postprocess_fn} qos=false ! '
            "hailotracker class-id=-1 keep-tracked-frames=3 keep-new-frames=3 keep-lost-frames=10 ! "
            "appsink name=sink emit-signals=true max-buffers=2 drop=true sync=false"
        )
    # In-process backends: frames come out raw and the detector runs on this slot's streaming thread.
    return head + "appsink name=sink emit-signals=true max-buffers=2 drop=true sync=false"


async def _stop_pipeline(p: Gst.Pipeline | None, what: str) -> None:
    # set_state(NULL) can block for a long time after a HailoRT error, so
    # keep it off the event loop and give up waiting after a few seconds.
    if p is None:
        return
    try:
        await asyncio.wait_for(asyncio.to_thread(p.set_state, Gst.State.NULL), timeout=5)
    except asyncio.TimeoutError:
        global abandoned
        abandoned += 1
        log.error("%s: pipeline did not stop within 5s; abandoning it", what)


class Tier1Slot:
    """One decode + Hailo pipeline, lent to one camera at a time."""

    def __init__(self, cfg: Config, index: int, codec: str, fps: int):
        self.cfg, self.index, self.codec, self.fps = cfg, index, codec, fps
        self.name = f"tier1-{codec}-{index}"
        self.owner: CameraPipeline | None = None
        self.since = 0.0          # wall time the current owner got the slot
        self.session_rt = 0       # running time of the owner's first frame; older frames are dropped
        self.pipeline: Gst.Pipeline | None = None
        self.appsrc = None
        self.frames = 0

    def build(self) -> None:
        self.pipeline = Gst.parse_launch(tier1_description(self.cfg, self.codec, self.fps, net_size(self.cfg)))
        self.pipeline.get_by_name("sink").connect("new-sample", self._on_sample)
        self.appsrc = self.pipeline.get_by_name("src")
        self.pipeline.set_state(Gst.State.PLAYING)

    def running_time(self) -> int:
        clock = self.pipeline.get_clock() if self.pipeline else None
        return clock.get_time() - self.pipeline.get_base_time() if clock else 0

    def push(self, au: bytes, key: bool) -> bool:
        b = Gst.Buffer.new_wrapped(au)
        if not key:
            b.set_flags(Gst.BufferFlags.DELTA_UNIT)
        return self.appsrc.emit("push-buffer", b) == Gst.FlowReturn.OK

    def _on_sample(self, sink) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        owner = self.owner
        if sample is None or owner is None:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        if buf.pts != Gst.CLOCK_TIME_NONE and buf.pts < self.session_rt:
            return Gst.FlowReturn.OK  # still in flight from the previous owner
        self.frames += 1
        caps = self.pipeline.get_by_name("conv").get_static_pad("src").get_current_caps()
        size = None
        if caps:
            st = caps.get_structure(0)
            size = (st.get_value("width"), st.get_value("height"))
        owner.on_tier1_frame(buf, size)
        return Gst.FlowReturn.OK


class Tier1Pool:
    """Shares a few Tier 1 slots among many cameras, per codec."""

    def __init__(self, cfg: Config, cameras: list[Camera]):
        self.cfg = cfg
        self.lock = threading.Lock()
        codecs = sorted({c.codec for c in cameras})
        fps = max((c.fps for c in cameras), default=10)
        # Shadow/off cameras want Tier 1 all the time, so give them a slot each (battery cameras only borrow one).
        always = sum(1 for c in cameras if not c.wakes and c.gate_config(cfg.gate).mode != "on")
        n = max(cfg.tier1_slots, always)
        self.slots = {codec: [Tier1Slot(cfg, i, codec, fps) for i in range(n)] for codec in codecs}
        self.waiting: list[CameraPipeline] = []   # first come, first served
        self.cameras: list[CameraPipeline] = []   # every camera using the pool (for queue stats)
        self.denied = 0  # times a camera had to queue for a slot (kept as "denied" in the heartbeat)
        self.occupancy = Occupancy()   # slots busy and cameras waiting over time (concurrency.py)

    def all_slots(self) -> list[Tier1Slot]:
        return [s for v in self.slots.values() for s in v]

    def _note(self) -> None:
        """Record slots busy / cameras waiting after a change (call with self.lock held)."""
        self.occupancy.change(sum(1 for s in self.all_slots() if s.owner is not None), len(self.waiting))

    def acquire(self, cam: "CameraPipeline") -> Tier1Slot | None:
        with self.lock:
            # A free slot goes to the camera that has waited longest for this codec, not whoever asks first.
            ahead = next((c for c in self.waiting if c.cam.codec == cam.cam.codec), None)
            if ahead is not None and ahead is not cam:
                if cam not in self.waiting:
                    self.waiting.append(cam)
                    self.denied += 1
                    self._note()
                return None
            for slot in self.slots[cam.cam.codec]:
                if slot.owner is None and slot.pipeline is not None:
                    self._give(slot, cam)
                    if cam in self.waiting:
                        self.waiting.remove(cam)
                    self._note()
                    return slot
            if cam not in self.waiting:
                self.waiting.append(cam)
                self.denied += 1
                self._note()
            return None

    def release(self, slot: Tier1Slot, cam: "CameraPipeline") -> None:
        with self.lock:
            if slot.owner is cam:
                slot.owner = None
            if cam in self.waiting:
                self.waiting.remove(cam)
            self._note()

    def leave_queue(self, cam: "CameraPipeline") -> None:
        with self.lock:
            if cam in self.waiting:
                self.waiting.remove(cam)
                self._note()

    def should_yield(self, slot: Tier1Slot, now: float) -> bool:
        """Someone is waiting for this codec and the owner has had its turn."""
        if now - slot.since < self.cfg.slot_max_s:
            return False
        with self.lock:
            return any(c.cam.codec == slot.codec for c in self.waiting)

    def queue_stats(self, now: float) -> dict:
        with self.lock:
            waiting = list(self.waiting)
        cams = [c for c in self.cameras if c.backlog]
        return {"waiting": len(waiting),
                "oldest_wait_s": round(max((c.backlog.age(now) for c in waiting), default=0.0), 1),
                "backlog_frames": sum(len(c.backlog) for c in cams),
                "backlog_s": round(max((c.backlog.age(now) for c in cams), default=0.0), 1),
                "dropped": sum(c.backlog.dropped for c in self.cameras)}

    @staticmethod
    def _give(slot: Tier1Slot, cam: "CameraPipeline") -> None:
        cam.box_tracker.reset()   # track ids never carry over between slot sessions (as with hailotracker)
        slot.owner = cam
        slot.since = time.time()
        slot.session_rt = slot.running_time()

    async def run(self, stopping: Callable[[], bool]) -> None:
        """Build the slots and rebuild any that error. Owners are released on error."""
        for slot in self.all_slots():
            slot.build()
        want = Gst.MessageType.ERROR | Gst.MessageType.WARNING
        while not stopping():
            for slot in self.all_slots():
                msg = slot.pipeline.get_bus().timed_pop_filtered(0, want) if slot.pipeline else None
                if msg is None:
                    continue
                err, dbg = msg.parse_error() if msg.type == Gst.MessageType.ERROR else msg.parse_warning()
                if msg.type == Gst.MessageType.WARNING:
                    log.warning("%s: %s", slot.name, err.message)
                    continue
                log.error("%s: %s (%s); rebuilding", slot.name, err.message, dbg)
                owner = slot.owner
                with self.lock:
                    slot.owner = None
                p, slot.pipeline = slot.pipeline, None
                if owner:
                    owner.slot_lost(slot, err.message)
                await _stop_pipeline(p, slot.name)
                await asyncio.sleep(1)
                slot.build()
            await asyncio.sleep(0.1)

    async def stop(self) -> None:
        for slot in self.all_slots():
            p, slot.pipeline = slot.pipeline, None
            await _stop_pipeline(p, slot.name)


class CameraPipeline:
    """Tier 0 ingest for one camera, borrowing a Tier 1 slot while its gate is open."""

    def __init__(self, cfg: Config, cam: Camera, loop: asyncio.AbstractEventLoop,
                 on_result: Callable[[Result], None], pool: Tier1Pool):
        self.cfg, self.cam, self.loop, self.on_result, self.pool = cfg, cam, loop, on_result, pool
        self.gcfg = cam.gate_config(cfg.gate)
        self.tracker = EventTracker(cfg.policy)
        self.detector = detector_for(cfg)          # None: the Hailo pipeline detects and tracks
        self.net = self.detector.input_size if self.detector else (NET_W, NET_H)
        self.box_tracker = IoUTracker()            # track ids for in-process backends
        self._cur: tuple | None = None             # (buffer, source size) of the frame being processed
        self._cur_rgb: np.ndarray | None = None
        if cfg.policy.appearance_ssim > 0:
            self.tracker.appearance = AppearanceMemory(self._crop_current, threshold=cfg.policy.appearance_ssim,
                                                       window_s=cfg.policy.repeat_window_s)
        self.debug = DebugLog()
        self.tracker.on_note = lambda now, tid, label, outcome: self.debug.add(
            now, "track", track=tid, label=label, outcome=outcome)
        self.clips: ClipRecorder | None = None
        self.main: Gst.Pipeline | None = None
        self._main_last = 0.0    # when the full-resolution stream last delivered a frame
        if cfg.clips.enabled and not cam.is_file:
            codec = (cam.main_codec or cam.codec) if cam.main_url else cam.codec
            self.clips = ClipRecorder(cfg.clips, cam.site, cam.name, codec, on_done=self._clip_done)
            self.clips.source = "main" if cam.main_url else "sub"
        self._waiting = False
        self._best: dict[str, np.ndarray] = {}   # event id -> frame at its best confidence so far
        self.lock = threading.Lock()
        self.stats = CameraStats()
        self.gate = MotionGate(self.gcfg)
        # shadow: motion vectors while the gate is open, travel vs sway (motionvectors.py, libemd_mvprobe.so)
        self.mv = MotionVectorProbe(cfg.mv, cam.codec, cam.name) if cfg.mv.enabled else None
        self._mv_best: dict[str, dict] = {}   # event id -> its best motion-vector score so far
        self._mv_scored = 0.0
        self._mv_checked = 0.0
        self._mv_travel = -1e18     # last time the motion vectors showed a travelling blob (mv_confirm_blob)
        self._mv_confirmed = False
        self.tier1_gated = 0        # frames the gate was open but Tier 1 waited for the motion vectors
        self.ingest: Gst.Pipeline | None = None
        self.slot: Tier1Slot | None = None
        self._gop: list[tuple[bytes, bool]] = []  # encoded frames since the last keyframe
        self._key: tuple[bytes, float] | None = None  # the last keyframe and when it arrived (for stills)
        self._need_key = True   # next frame into the slot must start at a keyframe
        self._stopping = False
        self.waits = 0          # frames the gate was open but no slot was free
        self.wake: WakeScheduler | None = None
        self._wake_evt: asyncio.Event | None = None
        if cam.wakes:
            self.wake = WakeScheduler(cam.wake_every, cam.wake_seconds, cam.wake_on_motion,
                                      cam.wake_min_gap, cam.wake_timeout)
            self.stats.state = self.wake.state
        # Frames waiting for (or catching up in) Tier 1; replayed, not skipped (tier1queue.py)
        self.backlog = Backlog(cfg.tier1_backlog_s, int(cfg.tier1_backlog_mb * (1 << 20)))
        self.capture = CaptureClock()
        pool.cameras.append(self)
        self._trace = None
        if self.gcfg.trace_dir:
            os.makedirs(self.gcfg.trace_dir, exist_ok=True)
            self._trace = open(os.path.join(self.gcfg.trace_dir, f"{cam.name}.csv"), "a", buffering=1 << 16)

    # -- lifecycle ---------------------------------------------------------
    def _build(self) -> None:
        self.ingest = Gst.parse_launch(ingest_description(self.cam))
        self.ingest.get_by_name("ingest").connect("new-sample", self._on_au)
        self._gop, self._need_key = [], True
        if self.cam.main_url and self.clips is not None and self.clips.source == "main":
            self.main = Gst.parse_launch(main_description(self.cam))
            self.main.get_by_name("main").connect("new-sample", self._on_main_au)
        self.gate = MotionGate(self.gcfg)  # re-learn the baseline after a reconnect

    def _clip_done(self, meta: dict) -> None:
        self.debug.add(time.time(), "clip", file=meta["file"], seconds=round(meta["end"] - meta["start"], 1),
                       events=meta["events"])
        self.loop.call_soon_threadsafe(self.on_result, Result(self.cam.name, clips=[meta]))

    def _drop_slot(self) -> None:
        slot, self.slot = self.slot, None
        if slot:
            self.pool.release(slot, self)
            self.debug.add(time.time(), "slot", action="released", slot=slot.name)
        self.pool.leave_queue(self)

    async def _teardown(self) -> None:
        ingest, self.ingest = self.ingest, None
        await _stop_pipeline(ingest, self.cam.name)
        main, self.main = self.main, None
        await _stop_pipeline(main, self.cam.name + " (main)")
        self._drop_slot()
        self.backlog.clear()
        if self.clips:
            self.clips.flush()
        if self.gate.is_open:
            self.gate._close(time.time())
            self._motion("close", time.time(), self.mv.stop(time.time()) if self.mv else None)

    async def run(self) -> None:
        """Run until stop(); rebuild with backoff on error (camera reboot, network blip)."""
        if self.wake is not None:
            await self._run_wake()
            return
        backoff = 1.0
        while not self._stopping:
            self._build()
            self.ingest.set_state(Gst.State.PLAYING)
            if self.main is not None:
                self.main.set_state(Gst.State.PLAYING)
            self.stats.state = "playing"
            ok = await self._watch_bus()
            await self._teardown()
            with self.lock:
                self._emit(self.tracker.flush(), None)
            if self._stopping:
                break
            self.stats.restarts += 1
            self.stats.state = "reconnecting"
            backoff = 1.0 if ok else min(backoff * 2, 30.0)
            log.warning("%s: restarting in %.0fs", self.cam.name, backoff)
            await asyncio.sleep(backoff)
        self.stats.state = "stopped"
        if self._trace:
            self._trace.close()

    # -- battery cameras (mode = "wake") ---------------------------------------
    def wake_motion(self) -> bool:
        """The camera's own motion alert (MQTT). Call on the event loop. True if it will wake the camera."""
        if self.wake is None or not self.wake.motion():
            return False
        self.debug.add(time.time(), "wake", action="motion alert: waking")
        if self._wake_evt is not None:
            self._wake_evt.set()
        return True

    def wake_request(self) -> bool:
        """Someone wants to see the camera now (console "Wake now"). Call on the event loop."""
        if self.wake is None or not self.wake.request():
            return False
        self.debug.add(time.time(), "wake", action="wake requested")
        if self._wake_evt is not None:
            self._wake_evt.set()
        return True

    async def _run_wake(self) -> None:
        """Sleep until the scheduler says wake, stream for one window, close, repeat. Never two windows at once."""
        w = self.wake
        self._wake_evt = asyncio.Event()
        while not self._stopping:
            self.stats.state = w.state
            reason = w.due()
            if not reason:
                self._wake_evt.clear()
                try:   # wake early on a motion alert or request; look at _stopping at least once a second
                    await asyncio.wait_for(self._wake_evt.wait(), timeout=max(0.05, min(w.seconds_until_due(), 1.0)))
                except asyncio.TimeoutError:
                    pass
                continue
            w.start(reason)
            self.stats.state = w.state
            self.debug.add(time.time(), "wake", action="open", reason=reason)
            log.info("%s: waking (%s)", self.cam.name, reason)
            error = ""
            try:
                self._build()
                self.ingest.set_state(Gst.State.PLAYING)
                if self.main is not None:
                    self.main.set_state(Gst.State.PLAYING)
                error = await self._watch_wake()
            except Exception as ex:  # noqa: BLE001  bad pipeline description, GStreamer refused
                error = str(ex) or type(ex).__name__
            await self._teardown()
            with self.lock:
                self._emit(self.tracker.flush(), None)
            frames = w.state == "awake"
            w.finish(error)
            self.stats.state = w.state
            self.stats.last_error = w.last_error
            self.debug.add(time.time(), "wake", action="close", frames=frames, error=w.last_error,
                           next_wake=round(w.next_wake, 3))
            if w.last_error:
                log.warning("%s: wake failed (%s); %d in a row, next try in %.0fs", self.cam.name, w.last_error,
                            w.failures, w.next_wake - time.time())
            else:
                log.info("%s: asleep; next scheduled wake in %.0fs", self.cam.name, w.next_wake - time.time())
        self.stats.state = "stopped"
        if self._trace:
            self._trace.close()

    async def _watch_wake(self) -> str:
        """Poll the ingest bus until the wake window is over. Returns an error message, or "" for a clean window."""
        bus = self.ingest.get_bus()
        want = Gst.MessageType.ERROR | Gst.MessageType.EOS | Gst.MessageType.WARNING
        while not self._stopping and not self.wake.window_over():
            msg = bus.timed_pop_filtered(0, want)
            if msg is None:
                await asyncio.sleep(0.1)
                continue
            if msg.type == Gst.MessageType.EOS:
                return ""
            err, dbg = msg.parse_error() if msg.type == Gst.MessageType.ERROR else msg.parse_warning()
            if msg.type == Gst.MessageType.WARNING:
                log.warning("%s: %s", self.cam.name, err.message)
                continue
            log.error("%s: %s (%s)", self.cam.name, err.message, dbg)
            return err.message or "stream error"
        return ""

    def keyframe(self) -> tuple[bytes, float] | None:
        """The latest keyframe access unit and its arrival time, or None (camera not streaming yet)."""
        return self._key

    def stop(self) -> None:
        self._stopping = True

    async def _watch_bus(self) -> bool:
        """Poll the ingest bus from asyncio (no GLib main loop needed). Returns True on clean EOS."""
        bus = self.ingest.get_bus()
        want = Gst.MessageType.ERROR | Gst.MessageType.EOS | Gst.MessageType.WARNING
        if self.clips is not None and self.cam.main_url and self.clips.source == "sub":
            # a fresh rebuild retries the full-resolution stream
            codec = self.cam.main_codec or self.cam.codec
            self.clips = ClipRecorder(self.cfg.clips, self.cam.site, self.cam.name, codec, on_done=self._clip_done)
            self.clips.source = "main"
            self.main = Gst.parse_launch(main_description(self.cam))
            self.main.get_by_name("main").connect("new-sample", self._on_main_au)
            self.main.set_state(Gst.State.PLAYING)
        self._main_last = time.time() if self.main is not None else 0.0
        last_frames, stall_since = -1, time.monotonic()
        while not self._stopping:
            if self.main is not None:
                mm = self.main.get_bus().timed_pop_filtered(0, Gst.MessageType.ERROR)
                if mm is not None:
                    self._main_failed(mm.parse_error()[0].message)
            msg = bus.timed_pop_filtered(0, want)
            if msg is None:
                # Watchdog: an RTSP source can go silent without erroring.
                if self.stats.frames != last_frames:
                    last_frames, stall_since = self.stats.frames, time.monotonic()
                elif time.monotonic() - stall_since > 20:
                    self.stats.last_error = "no frames for 20s"
                    log.error("%s: %s", self.cam.name, self.stats.last_error)
                    return False
                await asyncio.sleep(0.1)
                continue
            if msg.type == Gst.MessageType.EOS:
                # A file loops by rebuilding the ingest pipeline.
                if self.cam.is_file and not self.cam.loop:
                    self._stopping = True
                return True
            err, dbg = msg.parse_error() if msg.type == Gst.MessageType.ERROR else msg.parse_warning()
            if msg.type == Gst.MessageType.WARNING:
                log.warning("%s: %s", self.cam.name, err.message)
                continue
            self.stats.last_error = err.message
            log.error("%s: %s (%s)", self.cam.name, err.message, dbg)
            return False
        return True

    def slot_lost(self, slot: Tier1Slot, why: str) -> None:
        """Called by the pool when this camera's slot pipeline failed."""
        if self.slot is slot:
            self.slot = None
            self.stats.last_error = f"{slot.name}: {why}"

    # -- Tier 0: ingest streaming thread -----------------------------------
    def _on_au(self, sink) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        now = time.time()
        key = not buf.has_flags(Gst.BufferFlags.DELTA_UNIT)
        n = buf.get_size()
        self.stats.frames += 1
        self.stats.bytes_in += n
        self.stats.last_frame = now

        if self.wake is not None:
            self.wake.first_frame(now)      # waking -> awake: the window runs from here
            transition = None               # no gate: every frame of the window goes to Tier 1
        else:
            transition = self.gate.feed(now, n, key)
        if transition:
            mv = self.mv.stop(now) if transition == "close" and self.mv else None
            if transition == "close":
                self._mv_travel = -1e18   # the next opening needs its own travelling blob
            self._motion(transition, now, mv)
        if self._trace:
            self._trace.write(f"{now:.3f},{n},{int(key)},{self.gate.last_z:.2f},{int(self.gate.is_open)}\n")

        ok, info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.OK
        try:
            au = bytes(info.data)
        finally:
            buf.unmap(info)
        if self.clips and self.clips.source == "sub":
            self.clips.feed(now, au, key)
        elif self.clips and now - self._main_last > 20 and self._main_last:
            self._main_failed("full-resolution stream silent for 20 s")
        if key:
            self._gop = [(au, True)]
            self._key = (au, now)
        elif self._gop:
            self._gop.append((au, False))
            if len(self._gop) > 300:  # camera with a very long GOP: don't grow without bound
                self._gop = []
        if self.mv is not None and self.gate.is_open:
            if self.mv.active:
                self.mv.feed(au, key, now)
            else:
                self.mv.start(now, self._gop)   # from the last keyframe, this frame included

        want = self.gate.is_open or self.gcfg.mode != "on"
        if self.wake is not None:
            want = self.wake.active
        elif want and self.gcfg.mv_confirm_blob > 0 and self.gcfg.mode == "on":
            want = self._mv_confirm(now)
        if want and self.slot is not None and self.pool.should_yield(self.slot, now):
            self._drop_slot()  # had a long turn and others are queued: go to the back, frames kept
            self.backlog.seed(self._gop[:-1], now)
        if self.slot is None and want and not self.backlog:
            self.backlog.seed(self._gop[:-1], now)   # from the last keyframe, so a decoder can start
        if want and (self.slot is None or self.backlog):
            self.backlog.put(au, key, now)           # queued: checked when a slot is free, not skipped
        if (want or self.backlog) and self.slot is None:
            self.slot = self.pool.acquire(self)
            if self.slot is None:
                self.waits += 1
                if not self._waiting:
                    self._waiting = True
                    self.debug.add(now, "slot", action="queued: every detection slot is busy, frames kept")
            else:
                self._waiting = False
                behind = self.backlog.age(now)
                self.debug.add(now, "slot", action="got" + (f", {behind:.1f} s behind" if behind > 1.5 else ""),
                               slot=self.slot.name)
                self._need_key = True
                self.capture.reset()
                if not self.backlog:                  # not queued: replay the GOP as before
                    for frame, k in self._gop[:-1]:
                        self._push(frame, k, now)
        if self.slot is not None and self.backlog:
            # Catch up: more than one queued frame per incoming frame until the backlog is empty.
            for f in self.backlog.take(max(1, int(round(self.cfg.tier1_catchup)))):
                self._push(f.au, f.key, f.ts)
        elif want and self.slot is not None:
            self._push(au, key, now)
        elif not want and self.slot is not None:
            self._drop_slot()
        elif not want and not self.backlog:
            self.pool.leave_queue(self)
        if self.slot is None and not self.backlog:
            # Nothing reaches Tier 1, so age tracks out from here (ends open events). Not while frames are
            # queued: those are checked later, with their own (earlier) times.
            with self.lock:
                self._emit(self.tracker.update(now, []), None)
        return Gst.FlowReturn.OK

    def _mv_confirm(self, now: float) -> bool:
        """mv_confirm_blob: Tier 1 runs only while the motion vectors show something travelling (or a moving track)."""
        if self.mv is None or not self.mv.supported:
            return True     # no motion vectors on this camera: plain gate
        if now - self._mv_checked >= 0.2:
            self._mv_checked = now
            s = self.mv.summary()
            if s and s["travel_blob"] >= self.gcfg.mv_confirm_blob:
                self._mv_travel = now
        ok = now - max(self._mv_travel, self.gate.last_tier1) <= self.gcfg.mv_confirm_hold_s
        if ok != self._mv_confirmed:
            self._mv_confirmed = ok
            self.debug.add(now, "slot", action="motion vectors: something travels, Tier 1 on" if ok
                           else "motion vectors: nothing travels, Tier 1 off")
        if not ok:
            self.tier1_gated += 1
        return ok

    def _on_main_au(self, sink) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.OK
        try:
            au = bytes(info.data)
        finally:
            buf.unmap(info)
        self._main_last = time.time()
        clips = self.clips
        if clips is not None and clips.source == "main":
            clips.feed(self._main_last, au, not buf.has_flags(Gst.BufferFlags.DELTA_UNIT))
        return Gst.FlowReturn.OK

    def _main_failed(self, why: str) -> None:
        """Fall back to sub-stream clips until the next rebuild (one clip never mixes the two streams)."""
        if self.clips is None or self.clips.source != "main":
            return
        log.warning("%s: %s; clips use the sub-stream for now", self.cam.name, why)
        self.debug.add(time.time(), "clip", file="", seconds=0, events=[], note=f"full-resolution stream: {why}")
        self.clips.flush()
        self.clips = ClipRecorder(self.cfg.clips, self.cam.site, self.cam.name, self.cam.codec, on_done=self._clip_done)
        self.clips.source = "sub"
        main, self.main = self.main, None
        if main is not None:
            main.set_state(Gst.State.NULL)

    def _push(self, au: bytes, key: bool, ts: float | None = None) -> None:
        slot = self.slot
        if slot is None:
            return
        if self._need_key:
            if not key:
                return
            self._need_key = False
        self.capture.pushed(slot.running_time(), time.time() if ts is None else ts)
        if not slot.push(au, key):
            self._need_key = True

    def _motion(self, kind: str, now: float, mv: dict | None = None) -> None:
        g = self.gate
        doc = {"kind": kind, "ts": now, "z": round(g.last_z, 2), "floor": round(g.floor, 1),
               "open_s": round(now - g.opened_at, 2) if kind == "close" else 0.0, "mode": self.gcfg.mode,
               "reason": g.last_reason if kind == "open" else ""}
        if mv is not None:
            doc["mv"] = mv
        log.debug("%s motion %s %s", self.cam.name, kind, doc["reason"])
        self.debug.add(now, "gate", action=kind, z=doc["z"], floor=doc["floor"], reason=doc["reason"],
                       open_s=doc["open_s"])
        self.loop.call_soon_threadsafe(self.on_result, Result(self.cam.name, motion=[doc]))

    # -- Tier 1: called on a slot's streaming thread -----------------------
    def _crop_current(self, bbox) -> np.ndarray | None:
        """RGB crop of a box (normalised to the source frame) from the frame being processed, for appearance."""
        if self._cur_rgb is None and self._cur is not None:
            buf, _ = self._cur
            ok, info = buf.map(Gst.MapFlags.READ)
            if not ok:
                return None
            try:
                self._cur_rgb = np.ndarray((self.net[1], self.net[0], 3), np.uint8, info.data).copy()
            finally:
                buf.unmap(info)
        if self._cur_rgb is None:
            return None
        px, py, cw, ch = letterbox_geometry(self._cur[1], self.net)
        x0, y0, x1, y1 = bbox
        return self._cur_rgb[int(py + y0 * ch):int(py + y1 * ch) + 1, int(px + x0 * cw):int(px + x1 * cw) + 1]

    def on_tier1_frame(self, buf: Gst.Buffer, size: tuple[int, int] | None) -> None:
        wall = time.time()
        # When the frame arrived from the camera: later than wall only for replayed (queued) frames.
        now = self.capture.capture_ts(buf.pts, wall) if buf.pts != Gst.CLOCK_TIME_NONE else wall
        self.stats.tier1_frames += 1
        if size:
            self.stats.source_size = size
        nw, nh = self.net
        dets = []
        if self.detector is None:
            for d in hailo.get_roi_from_buffer(buf).get_objects_typed(hailo.HAILO_DETECTION):
                ids = d.get_objects_typed(hailo.HAILO_UNIQUE_ID)
                if not ids:
                    continue
                b = d.get_bbox()
                box = unletterbox((b.xmin(), b.ymin(), b.xmin() + b.width(), b.ymin() + b.height()), size)
                dets.append(Detection(ids[0].get_id(), d.get_label(), d.get_confidence(), box))
        else:
            ok, info = buf.map(Gst.MapFlags.READ)
            if not ok:
                return
            try:
                rgb = np.ndarray((nh, nw, 3), np.uint8, info.data)
                raw = self.detector.detect(rgb)
            finally:
                buf.unmap(info)
            for d in self.box_tracker.update(raw):
                dets.append(Detection(d.track_id, d.label, d.confidence, unletterbox(d.bbox, size, self.net)))
        self.stats.detections += len(dets)
        self.debug.frame(now, [(d.track_id, d.label, d.confidence) for d in dets], self.tracker.policy.min_confidence)

        with self.lock:
            self._cur, self._cur_rgb = (buf, size), None
            events = self.tracker.update(now, dets)
            self._cur = None
            if self.tracker.moving(now):
                self.gate.tier1_moving(now)
            if self.mv is not None and now - self._mv_scored >= 1.0:
                self._mv_scored = now
                self._score_live()
            improved = self.tracker.take_improved()
            if improved:
                ok, info = buf.map(Gst.MapFlags.READ)
                if ok:
                    try:
                        best = np.ndarray((nh, nw, 3), np.uint8, info.data).copy()
                    finally:
                        buf.unmap(info)
                    for eid in improved:
                        self._best[eid] = best
            if events:
                frame = None
                if any(e.want_snapshot for e in events):
                    ok, info = buf.map(Gst.MapFlags.READ)
                    if ok:
                        try:
                            frame = np.ndarray((nh, nw, 3), np.uint8, info.data).copy()
                        finally:
                            buf.unmap(info)
                self._emit(events, frame)

    def _score_live(self) -> None:
        """Once a second: score each reported track's current box; the end event carries the best."""
        for eid, box in self.tracker.live_boxes():
            sc = self.mv.score_box(box)
            if sc and sc["active"] and sc["eff"] >= self._mv_best.get(eid, {}).get("eff", -1.0):
                self._mv_best[eid] = sc

    def _emit(self, events: list[Event], frame: np.ndarray | None) -> None:
        if not events:
            return
        self.stats.events += len(events)
        now = time.time()
        for e in events:
            if self.mv is not None and e.mv is None:
                # start: the box as it qualified; end: the best score over the event's life
                best = self._mv_best.pop(e.event_id, None) if e.kind == "end" else None
                e.mv = best or self.mv.score_box(e.bbox)
            self.debug.add(now, "event", action=e.kind, event_id=e.event_id, label=e.label,
                           confidence=round(e.max_confidence, 2), mv=e.mv)
            if self.clips:
                (self.clips.event_start if e.kind == "start" else self.clips.event_end)(e.event_id, now)
        snaps = {}
        for e in events:
            if e.kind == "start" and e.want_snapshot and frame is not None:
                snaps[e.event_id] = self._snapshot(frame, e)
            elif e.kind == "end":
                best = self._best.pop(e.event_id, None)   # the track's best frame replaces the first one
                if best is not None:
                    snaps[e.event_id] = self._snapshot(best, e)
        self.loop.call_soon_threadsafe(self.on_result, Result(self.cam.name, events, snaps))

    def _snapshot(self, frame: np.ndarray, e: Event) -> bytes:
        sw, sh = self.stats.source_size or self.net
        px, py, cw, ch = letterbox_geometry(self.stats.source_size, self.net)
        frame = frame[round(py):round(py + ch), round(px):round(px + cw)]  # drop the padding
        w = self.cfg.snapshot_width
        h = max(1, round(w * sh / sw))
        img = cv2.cvtColor(cv2.resize(frame, (w, h), interpolation=cv2.INTER_AREA), cv2.COLOR_RGB2BGR)
        x0, y0, x1, y1 = e.bbox
        p0, p1 = (int(x0 * w), int(y0 * h)), (int(x1 * w), int(y1 * h))
        cv2.rectangle(img, p0, p1, (0, 200, 255), 2)
        label = f"{e.label} {e.confidence:.2f}"
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.6, 2)
        tx = min(max(0, p0[0]), w - tw - 2)  # keep the label inside the frame
        ty = p0[1] - 6 if p0[1] - 6 >= th + 2 else min(h - 4, p1[1] + th + 6)
        cv2.putText(img, label, (tx, ty), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 200, 255), 2)
        ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, self.cfg.snapshot_quality])
        return jpg.tobytes() if ok else b""
