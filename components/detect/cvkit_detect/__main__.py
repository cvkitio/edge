"""cvkit-detect: on-device detection on a Hailo, published to NATS JetStream.

Subjects (all stored in the local EDGE_DETECT stream, domain edge01, which the
hub's DETECT stream sources):

    events.motion.<site>.<camera>               JSON, Tier 0 gate open/close (no decode)
    events.detect.<site>.<camera>               JSON, schema cvkit.detect.v1 (Tier 1, Hailo)
    snapshots.<site>.<camera>.<event_id>        JPEG for a start event

and, not stored, a heartbeat every status_interval_s:

    edge.status.<site>.<edge>                   JSON

It also answers requests for a still of each camera (see thumbs.py):

    edge.thumb.<site>.<camera>                  request -> JPEG of the latest keyframe
    edge.debug.<site>.<camera>                  request {"since": ts} -> JSON timeline (debuglog.py)
    edge.clips.<site>.<camera>                  request {"since": ts} -> JSON list of clips on this box
    edge.clip.<site>.<camera>                   request {"file", "offset", "size"} -> a chunk of an MP4 clip
    edge.frame.<site>.<camera>                  request {"file", "t"} -> JPEG of the clip's frame at t seconds
    events.clip.<site>.<camera>                 JSON, schema cvkit.clip.v1, when a clip has been written
    edge.wake.<site>.<camera>                   request -> JSON: wake a battery camera now (mode = "wake")

Battery cameras (mode = "wake", wake.py) also listen to their own motion alerts on the [mqtt] broker
(the bridge's topic, neolink/<camera>/status/motion by default).

It watches KV cvkit_labels on its own server for what counts as a detection, per site and camera (labels.py).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import socket
import sys
import time

import gi
import nats
from nats.js.api import DiscardPolicy, StorageType, StreamConfig

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

from . import config as config_mod  # noqa: E402
from . import home, natsd  # noqa: E402
from . import pipeline as pipeline_mod  # noqa: E402
from . import clips as clips_mod  # noqa: E402
from . import thumbs  # noqa: E402
from . import wake as wake_mod  # noqa: E402
from .labels import LabelWatcher  # noqa: E402
from .pipeline import CameraPipeline, Result, Tier1Pool  # noqa: E402

log = logging.getLogger("cvkit_detect")


_REQUESTS: set = set()   # answers in flight (kept referenced so they aren't collected mid-way)


def spawn(handler):
    """nats-py runs a subscription's callbacks one after another, so one slow answer (a clip chunk, or a thumbnail
    decode while the model has every core busy) held up every request behind it. Answer each in its own task."""
    async def cb(msg):
        task = asyncio.create_task(handler(msg))
        _REQUESTS.add(task)
        task.add_done_callback(_REQUESTS.discard)
    return cb


class HostMeter:
    """CPU and memory this detector uses, for the heartbeat ("40 cameras on 1.9 of 4 cores"). The process's own CPU
    time (decode, gate, model: all in-process) over wall time since the last sample, the CPU it may use (cgroup
    quota in a container, else the machine's cores), and its resident memory."""

    def __init__(self):
        self.t, self.cpu = time.monotonic(), time.process_time()

    @staticmethod
    def cpu_limit() -> float:
        try:     # cgroup v2: "max 100000" (no limit) or "400000 100000" (4 cores)
            quota, period = open("/sys/fs/cgroup/cpu.max").read().split()[:2]
            if quota != "max":
                return round(int(quota) / int(period), 2)
        except (OSError, ValueError):
            pass
        return float(len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1))

    @staticmethod
    def rss_mb() -> float | None:
        try:
            for line in open("/proc/self/status"):
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024, 1)
        except (OSError, ValueError):
            pass
        return None

    def sample(self) -> dict:
        t, cpu = time.monotonic(), time.process_time()
        used = (cpu - self.cpu) / max(t - self.t, 1e-6)
        self.t, self.cpu = t, cpu
        return {"cpu_cores": round(used, 2), "cpu_limit": self.cpu_limit(), "mem_mb": self.rss_mb(),
                "machine_cores": os.cpu_count()}


class App:
    def __init__(self, cfg: config_mod.Config):
        self.cfg = cfg
        self.queue: asyncio.Queue[Result] = asyncio.Queue(maxsize=1000)
        self.cams: list[CameraPipeline] = []
        self.started = time.time()
        self.published = 0
        self.motion_published = 0
        self.publish_errors = 0

    def _on_result(self, r: Result) -> None:
        try:
            self.queue.put_nowait(r)
        except asyncio.QueueFull:
            self.publish_errors += 1
            log.error("publish queue full; dropping %d events from %s", len(r.events), r.camera)

    async def _ensure_stream(self, js) -> None:
        sc = StreamConfig(
            name=self.cfg.stream,
            subjects=["events.detect.>", "events.motion.>", "events.clip.>", "snapshots.>"],
            storage=StorageType.FILE,
            max_age=self.cfg.stream_max_age_days * 86400,
            max_bytes=self.cfg.stream_max_bytes,
            discard=DiscardPolicy.OLD,
            duplicate_window=120,
            allow_direct=True,
            description="cvkit-detect events and snapshots from this edge box",
        )
        try:
            await js.add_stream(sc)
        except Exception:  # already exists with different config -> update
            for attempt in range(4):
                try:
                    await js.update_stream(sc)
                    break
                except nats.errors.TimeoutError:
                    # Shrinking max_age or max_bytes makes the server purge first, which can outlast the request
                    # (2 days -> 1 h on the demo: four detectors crashed once). It carries on regardless: ask again.
                    if attempt == 3:
                        raise
                    log.warning("stream %s update timed out (purging?); asking again", sc.name)
                    await asyncio.sleep(5)

    async def _publisher(self, js) -> None:
        site_of = {c.name: c.site for c in self.cfg.cameras}
        while True:
            r = await self.queue.get()
            site = site_of.get(r.camera, self.cfg.site)
            for m in r.clips:
                try:
                    await js.publish(f"events.clip.{site}.{r.camera}", json.dumps(m).encode(),
                                     headers={"Nats-Msg-Id": f"clip:{m['file']}"})
                except Exception as ex:
                    log.warning("clip publish failed for %s: %s", r.camera, ex)
            for m in r.motion:
                doc = {"schema": "cvkit.motion.v1", "site": site, "camera": r.camera, "edge": self.cfg.edge, **m}
                try:
                    await js.publish(f"events.motion.{site}.{r.camera}", json.dumps(doc).encode(),
                                     headers={"Nats-Msg-Id": f"{r.camera}:{m['kind']}:{m['ts']:.3f}"})
                    self.motion_published += 1
                except Exception as ex:
                    self.publish_errors += 1
                    log.error("motion publish failed for %s: %s", r.camera, ex)
            for e in r.events:
                payload = e.to_dict(site=site, camera=r.camera, edge=self.cfg.edge, model=self.cfg.model)
                jpg = r.snapshots.get(e.event_id)
                try:
                    if jpg:
                        subj = f"snapshots.{site}.{r.camera}.{e.event_id}"
                        await js.publish(subj, jpg, headers={
                            "Nats-Msg-Id": f"{e.event_id}:snapshot:{e.kind}",   # end = the track's best frame
                            "Content-Type": "image/jpeg",
                            "Cvkit-Event-Id": e.event_id,
                            "Cvkit-Bbox": json.dumps([round(v, 4) for v in e.bbox]),   # the box drawn on this frame
                        })
                        payload["snapshot"] = {"subject": subj, "bytes": len(jpg)}
                    await js.publish(f"events.detect.{site}.{r.camera}", json.dumps(payload).encode(),
                                     headers={"Nats-Msg-Id": f"{e.event_id}:{e.kind}"})
                    self.published += 1
                    log.info("%s %s %s track=%d conf=%.2f%s", r.camera, e.kind, e.label, e.track_id,
                             e.max_confidence, f" duration={payload['duration_s']}s" if e.kind == "end" else "")
                except Exception as ex:  # local server down: JetStream is on this box, so rare
                    self.publish_errors += 1
                    log.error("publish failed for %s: %s", e.event_id, ex)

    async def _status(self, nc) -> None:
        """One heartbeat per site this box serves, listing that site's cameras."""
        prev = {c.cam.name: (0, 0, 0.0, time.monotonic()) for c in self.cams}
        host = HostMeter()
        while True:
            await asyncio.sleep(self.cfg.status_interval_s)
            cams = {}
            for c in self.cams:
                f0, t10, open0, t0 = prev[c.cam.name]
                now = time.monotonic()
                dt = max(now - t0, 1e-6)
                open_s = c.gate.total_open(time.time())
                cams[c.cam.name] = {
                    "state": c.wake.state if c.wake is not None else c.stats.state,
                    "fps": round((c.stats.frames - f0) / dt, 2),
                    "tier1_fps": round((c.stats.tier1_frames - t10) / dt, 2),
                    "gate": "open" if c.gate.is_open else "closed",
                    "gate_duty": round(max(0.0, min(1.0, (open_s - open0) / dt)), 3),   # the gate is rebuilt on restart
                    "gate_opens": c.gate.opens,
                    "frames": c.stats.frames,
                    "tier1_frames": c.stats.tier1_frames,
                    "slot_waits": c.waits,
                    "backlog_frames": len(c.backlog),
                    "backlog_s": round(c.backlog.age(time.time()), 1),
                    "backlog_dropped": c.backlog.dropped,
                    **({"mv_gated": c.tier1_gated} if c.gcfg.mv_confirm_blob > 0 else {}),
                    "events": c.stats.events,
                    "restarts": c.stats.restarts,
                    "source_size": c.stats.source_size,
                    "last_error": c.stats.last_error,
                    "labels": sorted(c.tracker.policy.labels),                 # what counts as a detection now
                    "min_confidence": c.tracker.policy.min_confidence,
                    "labels_from": getattr(c, "labels_from", "config"),        # camera | site | config
                    **({"mv": c.mv.stats()} if c.mv is not None else {}),
                    # battery camera: asleep / waking / awake / unreachable, last and next wake (wall time)
                    **({"mode": "wake", "wake": c.wake.status()} if c.wake is not None else {}),
                }
                prev[c.cam.name] = (c.stats.frames, c.stats.tier1_frames, open_s, now)
            tier1 = {"slots": len(self.pool.all_slots()),
                     "busy": sum(1 for s in self.pool.all_slots() if s.owner is not None),
                     "denied": self.pool.denied, **self.pool.queue_stats(time.time())}
            log.info("status tier1=%s %s", json.dumps(tier1), json.dumps(cams))
            playing = sum(1 for v in cams.values() if v["state"] == "playing")
            battery = {n: v["state"] for n, v in cams.items() if v.get("mode") == "wake"}
            log.info("summary: %d/%d camera(s) playing%s, %d event(s) published, gates open: %s", playing,
                     len(cams) - len(battery),
                     "; battery: " + ", ".join(f"{n} {s}" for n, s in battery.items()) if battery else "",
                     self.published, ", ".join(n for n, v in cams.items() if v["gate"] == "open") or "none")
            host_doc = host.sample()
            for site in sorted({c.site for c in self.cfg.cameras}):
                doc = {"edge": self.cfg.edge, "site": site, "model": self.cfg.model,
                       "uptime_s": round(time.time() - self.started), "published": self.published,
                       "publish_errors": self.publish_errors, "queue": self.queue.qsize(), "tier1": tier1,
                       "host": host_doc,                                          # CPU and memory of this box
                       "labels_default": sorted(self.cfg.policy.labels),        # detect.toml [events]
                       "min_confidence_default": self.cfg.policy.min_confidence,
                       "cameras": {n: v for n, v in cams.items()
                                   if next(c.site for c in self.cfg.cameras if c.name == n) == site}}
                try:
                    await nc.publish(f"edge.status.{site}.{self.cfg.edge}", json.dumps(doc).encode())
                except Exception as ex:
                    log.warning("status publish failed: %s", ex)

    async def _debug_api(self, nc) -> None:
        """Debug timeline and clips, served on request so nothing crosses the link unless someone looks."""
        cams = {(c.cam.site, c.cam.name): c for c in self.cams}
        root = os.path.realpath(self.cfg.clips.dir)
        CHUNK = 512 * 1024
        loop = asyncio.get_running_loop()

        async def reply(msg, data: bytes, headers: dict | None = None) -> None:
            if msg.reply:
                await nc.publish(msg.reply, data, headers=headers)

        def args(msg) -> dict:
            try:
                return json.loads(msg.data or b"{}")
            except ValueError:
                return {}

        async def on_debug(msg):
            _, _, site, name = msg.subject.split(".", 3)
            c = cams.get((site, name))
            if c is None:   # not ours: another box on this site may have it, and NATS takes the first answer
                return
            since = float(args(msg).get("since") or time.time() - 600)
            await reply(msg, json.dumps({"camera": name, "site": site, "now": time.time(),
                                         "entries": c.debug.since(since)[-3000:]}).encode())

        async def on_clips(msg):
            _, _, site, name = msg.subject.split(".", 3)
            if not os.path.isdir(os.path.join(root, site, name)):
                return      # never recorded here: stay quiet so the box that has the camera answers
            since = float(args(msg).get("since") or 0)
            found = await loop.run_in_executor(None, clips_mod.list_clips, self.cfg.clips.dir, site, name, since)
            await reply(msg, json.dumps(found).encode())

        async def on_clip(msg):
            _, _, site, name = msg.subject.split(".", 3)
            a = args(msg)
            if not os.path.isdir(os.path.join(root, site, name)):
                return
            path = os.path.realpath(os.path.join(root, str(a.get("file", ""))))
            if not path.startswith(os.path.join(root, site, name) + os.sep) or not path.endswith(".mp4") \
                    or not os.path.isfile(path):
                await reply(msg, b"", {"Cvkit-Error": "no such clip"})
                return
            off, size = int(a.get("offset") or 0), min(CHUNK, int(a.get("size") or CHUNK))

            def read() -> tuple[int, bytes]:     # off the event loop: disk reads mustn't stall other answers
                with open(path, "rb") as f:
                    f.seek(off)
                    return os.fstat(f.fileno()).st_size, f.read(size)
            total, data = await loop.run_in_executor(None, read)
            await reply(msg, data, {"Cvkit-Total": str(total), "Content-Type": "video/mp4"})

        async def on_frame(msg):
            """The frame at t seconds into one of this box's clips, for the console's zoom into part of it. The
            console asks for a frame instead of taking a picture from a browser, so a public viewer can zoom
            without uploading anything."""
            _, _, site, name = msg.subject.split(".", 3)
            if not os.path.isdir(os.path.join(root, site, name)):
                return      # never recorded here: another box on this site may have it, and NATS takes the first answer
            a = args(msg)
            path = os.path.realpath(os.path.join(root, str(a.get("file", ""))))
            if not path.startswith(os.path.join(root, site, name) + os.sep) or not path.endswith(".mp4") \
                    or not os.path.isfile(path):
                await reply(msg, b"", {"Cvkit-Error": "no such clip"})
                return
            try:
                t = float(a.get("t", 0))
                if not 0 <= t <= 3600:
                    raise ValueError
            except (TypeError, ValueError):
                await reply(msg, b"", {"Cvkit-Error": "t must be seconds into the clip"})
                return
            try:
                jpg = await loop.run_in_executor(None, thumbs.clip_frame_jpeg, path, t)
            except Exception as ex:  # noqa: BLE001
                log.warning("frame %s at %.2f s: %s", path, t, ex)
                await reply(msg, b"", {"Cvkit-Error": f"decode failed: {ex}"[:200]})
                return
            await reply(msg, jpg, {"Content-Type": "image/jpeg"})

        for site in sorted({c.site for c in self.cfg.cameras}):
            await nc.subscribe(f"edge.frame.{site}.*", cb=spawn(on_frame))
            await nc.subscribe(f"edge.debug.{site}.*", cb=spawn(on_debug))
            await nc.subscribe(f"edge.clips.{site}.*", cb=spawn(on_clips))
            await nc.subscribe(f"edge.clip.{site}.*", cb=spawn(on_clip))

    async def _thumbs(self, nc) -> None:
        """Answer edge.thumb.<site>.<camera> with a JPEG of that camera's latest keyframe."""
        cams = {c.cam.name: c for c in self.cams}
        cache = thumbs.ThumbCache()
        loop = asyncio.get_running_loop()

        async def reply(msg, data: bytes, headers: dict) -> None:
            if msg.reply:   # Msg.respond() takes no headers in this nats-py
                await nc.publish(msg.reply, data, headers=headers)

        async def on_req(msg):
            _, _, site, name = msg.subject.split(".", 3)
            cam = cams.get(name)
            if cam is None or cam.cam.site != site:
                return      # not ours: another box on this site may have it, and NATS takes the first answer
            try:
                width = min(1920, max(160, int(msg.data or 640)))
            except ValueError:
                width = 640
            k = cam.keyframe() if cam else None
            w = cam.wake if cam else None
            if w is not None and k is None:
                nxt = "" if w.active else f"; next look in {max(0, round(w.next_wake - time.time()))} s"
                await reply(msg, b"", {"Cvkit-Error": f"battery camera {w.state}: no picture yet{nxt}",
                                       "Cvkit-Wake": w.state})
                return
            if cam is None or k is None or (w is None and time.time() - k[1] > 30):
                why = "no recent picture (camera not streaming)"
                await reply(msg, b"", {"Cvkit-Error": why})
                return
            try:
                jpg = await loop.run_in_executor(None, cache.get, cam.cam.name, k[0], cam.cam.codec, width)
            except Exception as ex:  # noqa: BLE001
                log.warning("thumb %s: %s", cam.cam.name, ex)
                await reply(msg, b"", {"Cvkit-Error": f"decode failed: {ex}"[:200]})
                return
            # a battery camera answers with the picture from its last wake, and says it is asleep
            await reply(msg, jpg, {"Content-Type": "image/jpeg", "Cvkit-Ts": f"{k[1]:.3f}",
                                   **({"Cvkit-Wake": w.state} if w is not None else {})})

        for site in sorted({c.site for c in self.cfg.cameras}):
            await nc.subscribe(f"edge.thumb.{site}.*", cb=spawn(on_req))

    async def _wake_api(self, nc) -> None:
        """edge.wake.<site>.<camera>: wake a battery camera now (honours its wake_min_gap; never overlaps a wake)."""
        ours = {(c.cam.site, c.cam.name): c for c in self.cams}
        cams = {k: c for k, c in ours.items() if c.wake is not None}
        if not cams:
            return

        async def on_wake(msg):
            _, _, site, name = msg.subject.split(".", 3)
            if (site, name) not in ours:
                return      # not ours: another box on this site may have it, and NATS takes the first answer
            c = cams.get((site, name))
            if c is None:
                doc = {"ok": False, "error": "not a battery camera on this edge"}
            else:
                queued = c.wake_request()
                doc = {"ok": True, "queued": queued, **c.wake.status()}
            if msg.reply:
                await nc.publish(msg.reply, json.dumps(doc).encode())

        for site in sorted({s for s, _ in cams}):
            await nc.subscribe(f"edge.wake.{site}.*", cb=on_wake)

    def _motion_listener(self) -> asyncio.Task | None:
        """The battery cameras' own motion alerts, from the bridge's MQTT broker ([mqtt], wake_on_motion)."""
        by_topic: dict[str, list[CameraPipeline]] = {}
        for c in self.cams:
            if c.wake is not None and c.cam.wake_on_motion:
                by_topic.setdefault(c.cam.motion_topic, []).append(c)
        if not by_topic or self.cfg.mqtt is None:
            return None

        def on_message(topic: str, payload: bytes) -> None:
            if not wake_mod.is_motion(payload):
                return
            for pattern, cams in by_topic.items():
                if wake_mod.topic_matches(pattern, topic):
                    for c in cams:
                        if c.wake_motion():
                            log.info("%s: motion alert on %s; waking", c.cam.name, topic)

        sub = wake_mod.MQTTSubscriber(self.cfg.mqtt, list(by_topic), on_message,
                                      client_id=f"cvkit-detect-{self.cfg.edge}")
        return asyncio.create_task(sub.run(), name="mqtt")

    async def run(self) -> None:
        Gst.init(None)
        loop = asyncio.get_running_loop()
        nc = await nats.connect(self.cfg.nats_url, name=f"cvkit-detect@{self.cfg.edge}",
                                max_reconnect_attempts=-1, reconnect_time_wait=2)
        js = nc.jetstream()
        await self._ensure_stream(js)
        log.info("connected to %s; stream %s; model %s; %d camera(s)",
                 self.cfg.nats_url, self.cfg.stream, self.cfg.model, len(self.cfg.cameras))

        # codec = "auto": ask each camera (RTSP DESCRIBE) before anything is built for it
        await loop.run_in_executor(None, config_mod.resolve_codecs, self.cfg)
        self.pool = Tier1Pool(self.cfg, self.cfg.cameras)
        self.cams = [CameraPipeline(self.cfg, cam, loop, self._on_result, self.pool) for cam in self.cfg.cameras]
        stop = asyncio.Event()
        _on_signals(loop, stop.set)
        if hasattr(signal, "SIGUSR2"):   # SIGUSR2: write what the memory is made of (diagnostics only; not on Windows)
            from . import memdump
            loop.add_signal_handler(signal.SIGUSR2, lambda: memdump.dump(os.path.join(self.cfg.clips.dir, "..", "memdump")))

        pool_task = asyncio.create_task(self.pool.run(stop.is_set), name="tier1-pool")
        await asyncio.sleep(0.5)  # let the slots reach PLAYING before cameras borrow them
        log.info("tier1: %d slot(s) for %d camera(s)", len(self.pool.all_slots()), len(self.cams))
        tasks = [asyncio.create_task(c.run(), name=c.cam.name) for c in self.cams]
        pub = asyncio.create_task(self._publisher(js))
        status = asyncio.create_task(self._status(nc))
        # [events] labels per site and camera from KV cvkit_labels on this server, live (see labels.py)
        self.labels = LabelWatcher(self.cfg.policy.labels, self.cfg.policy.min_confidence, self.cams)
        self._labels_task = asyncio.create_task(self.labels.run(js), name="labels")   # held: runs until exit
        await self._thumbs(nc)
        await self._debug_api(nc)
        await self._wake_api(nc)
        mqtt = self._motion_listener()

        await stop.wait()
        log.info("stopping")
        for c in self.cams:
            c.stop()
        await asyncio.gather(*tasks, return_exceptions=True)  # each flushes open events
        await asyncio.gather(pool_task, return_exceptions=True)
        # The Tier 1 slots are not set to NULL: libgsthailo can segfault in
        # gst_object_unref when several hailonets sharing a vdevice tear down,
        # which would lose the end events still queued. main() exits with
        # os._exit instead, and closing the process releases the Hailo.
        while not self.queue.empty():  # let the publisher drain the end events
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.2)
        pub.cancel()
        status.cancel()
        if mqtt is not None:
            mqtt.cancel()
        await nc.drain()


def _on_signals(loop: asyncio.AbstractEventLoop, cb) -> None:
    """Ctrl+C / SIGTERM -> cb. Windows has no loop.add_signal_handler, so use signal.signal there."""
    sigs = [signal.SIGINT, signal.SIGTERM] + ([signal.SIGBREAK] if hasattr(signal, "SIGBREAK") else [])
    for sig in sigs:
        try:
            loop.add_signal_handler(sig, cb)
        except (NotImplementedError, RuntimeError):
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(cb))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="cvkit-detect", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", default="/etc/cvkit/detect.toml")
    ap.add_argument("--env-file", default=None,
                    help="KEY=VALUE file (CAMERA_USER, CAMERA_PASS) read before the config; "
                         "default: cameras.env next to the config, if present")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", force=True)
    env_file = args.env_file or os.path.join(os.path.dirname(os.path.abspath(args.config)), "cameras.env")
    if os.path.isfile(env_file):
        try:
            home.load_env_file(env_file)
        except OSError as ex:   # e.g. root-only on the Pi and we aren't root: systemd passes it instead
            log.debug("env file %s: %s", env_file, ex)
    cfg = config_mod.load(args.config)
    if not cfg.edge:
        cfg.edge = socket.gethostname()
    code = 0
    srv = None
    try:
        store = cfg.nats_embedded_dir or str(home.data_dir() / "nats")
        srv = natsd.maybe_start(cfg.nats_url, cfg.nats_embedded, store, cfg.nats_embedded_bin,
                                os.path.join(store, "nats-server.log"))
        loop = asyncio.new_event_loop()
        loop.run_until_complete(App(cfg).run())
    except Exception:
        logging.getLogger("cvkit_detect").exception("fatal")
        code = 1
    finally:
        if srv is not None:
            srv.stop()
    if pipeline_mod.abandoned:
        logging.getLogger("cvkit_detect").warning(
            "exiting without joining %d stuck pipeline(s)", pipeline_mod.abandoned)
    # Events are flushed and NATS drained. Leave without running GStreamer/HailoRT
    # finalizers (see App.run) or joining stuck streaming threads.
    logging.shutdown()
    sys.stdout.flush()
    os._exit(code)


if __name__ == "__main__":
    main()
