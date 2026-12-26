"""TOML configuration. See config.example.toml for every key."""

from __future__ import annotations

import logging
import os
import re
import urllib.parse
import socket
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path

from .clips import ClipConfig
from .events import EventPolicy
from .motion import GateConfig
from .motionvectors import MVConfig
from .discover import DiscoverConfig
from .wake import MQTTConfig

log = logging.getLogger(__name__)

POSTPROCESS_DIR = "/usr/lib/aarch64-linux-gnu/hailo/tappas/post_processes"


CODECS = ("h264", "h265", "auto")
MODES = ("always", "wake")

# Battery cameras (mode = "wake"): defaults and limits. Reasoning and sources: INSTALL.md,
# "Battery and solar cameras". In short (estimates): each wake costs the camera roughly 0.01-0.03 Wh,
# so a 10-minute schedule is ~1-4 Wh a day, which a 3-6 W panel replaces even on many winter days;
# once a minute is ~12-36 Wh a day, more than such a panel makes, so it is allowed but warned about.
WAKE_EVERY_S = 600
WAKE_SECONDS = 6
WAKE_MIN_GAP_S = 30
WAKE_TIMEOUT_S = 20
WAKE_EVERY_MIN_S = 60       # below this a battery camera never really sleeps
WAKE_EVERY_WARN_S = 300     # below this, warn: the battery will run down on a typical panel


@dataclass
class Camera:
    name: str
    url: str  # rtsp://... or a file path (looped, for testing)
    fps: int = 10
    loop: bool = True  # files only: rebuild and replay at end of file
    codec: str = "h264"  # h264 | h265 | auto: what the camera sends (Tier 0 parses it without decoding)
    gate: dict = field(default_factory=dict)  # per-camera overrides of [gate]
    main_url: str = ""  # optional full-resolution stream for clips (plates, faces, zoom); detection stays on url
    main_codec: str = ""  # codec of main_url (h264 | h265 | auto); default: same as codec
    site: str = ""  # the site this camera belongs to, when one box serves several; default: the top-level site
    # Battery cameras that sleep (wake.py). "always": stream all the time (default). "wake": open the stream
    # (via a bridge such as Neolink, which wakes the camera) on a schedule and on the camera's own motion
    # alert, for wake_seconds of frames, then close it so the camera sleeps again.
    mode: str = "always"
    wake_every: float = WAKE_EVERY_S         # seconds between scheduled looks
    wake_seconds: float = WAKE_SECONDS       # frames per look, from the first frame
    wake_on_motion: bool = True              # also wake when the camera reports motion (needs [mqtt])
    motion_topic: str = ""                   # default: neolink/<name>/status/motion
    wake_min_gap: float = WAKE_MIN_GAP_S     # no wake sooner than this after the last one ended
    wake_timeout: float = WAKE_TIMEOUT_S     # no picture this long after opening the stream: a failed wake

    def __post_init__(self):
        if self.mode not in MODES:
            raise ValueError(f"camera {self.name}: mode must be \"always\" or \"wake\", not {self.mode!r}")
        if self.mode == "wake":
            if self.wake_every < WAKE_EVERY_MIN_S:
                raise ValueError(f"camera {self.name}: wake_every must be at least {WAKE_EVERY_MIN_S} s "
                                 "(a battery camera woken more often never sleeps)")
            if self.wake_every < WAKE_EVERY_WARN_S:
                log.warning("camera %s: wake_every = %.0f s drains a battery camera faster than a typical "
                            "solar panel refills it; %d s plus wake_on_motion is the recommended setting",
                            self.name, self.wake_every, WAKE_EVERY_S)
            if not 2 <= self.wake_seconds <= 60:
                raise ValueError(f"camera {self.name}: wake_seconds must be between 2 and 60")
            if self.wake_min_gap < 0 or self.wake_timeout < 5:
                raise ValueError(f"camera {self.name}: wake_min_gap must be >= 0 and wake_timeout >= 5")
            self.motion_topic = self.motion_topic or f"neolink/{self.name}/status/motion"
        if self.codec not in CODECS:
            raise ValueError(f"camera {self.name}: codec must be h264, h265 or auto")
        if self.main_codec not in ("", *CODECS):
            raise ValueError(f"camera {self.name}: main_codec must be h264, h265 or auto")

    def gate_config(self, base: GateConfig) -> GateConfig:
        return replace(base, **self.gate) if self.gate else base

    @property
    def wakes(self) -> bool:
        return self.mode == "wake"

    @property
    def is_file(self) -> bool:
        return not self.url.startswith(("rtsp://", "rtsps://"))


@dataclass
class Config:
    site: str
    cameras: list[Camera]
    edge: str = field(default_factory=socket.gethostname)
    nats_url: str = "nats://127.0.0.1:4222"
    nats_embedded: str | bool = False   # start a local nats-server: false | true | "auto" (only if url is silent)
    nats_embedded_bin: str = ""         # default: $CVKIT_NATS_SERVER, <bundle>/bin, PATH (natsd.py)
    nats_embedded_dir: str = ""         # JetStream store; default: <data dir>/nats
    stream: str = "EDGE_DETECT"
    stream_max_age_days: float = 7
    stream_max_bytes: int = 4 * 1024**3
    backend: str = "hailo"    # hailo (Pi + AI HAT, in-pipeline) | onnx (ONNX Runtime: CoreML, CUDA, DirectML, OpenVINO, CPU)
    onnx_model: str = ""      # backend onnx: path to a YOLOX or YOLOv8/11 .onnx file
    onnx_format: str = "yolox"  # yolox | yolov8 (input and output conventions differ)
    onnx_providers: list[str] = field(default_factory=lambda: ["auto"])
    onnx_threads: int = 0     # 0 = onnxruntime's default
    hef: str = "/usr/share/hailo-models/yolov8s_h8l.hef"
    postprocess_so: str = f"{POSTPROCESS_DIR}/libyolo_hailortpp_post.so"
    postprocess_fn: str = "filter"
    nms_score_threshold: float = 0.3
    snapshot_width: int = 960
    snapshot_quality: int = 80
    tier1_slots: int = 6      # decode+Hailo pipelines shared by all cameras (per codec)
    slot_max_s: float = 15.0  # a camera holding a slot this long yields it if another is waiting
    tier1_backlog_s: float = 20.0   # a queued camera keeps this many seconds of frames for Tier 1; older are dropped
    tier1_backlog_mb: float = 16.0  # ... and at most this much per camera
    tier1_catchup: float = 2.0      # queued frames replayed per incoming frame once a slot is free
    status_interval_s: float = 30
    policy: EventPolicy = field(default_factory=EventPolicy)
    gate: GateConfig = field(default_factory=GateConfig)
    clips: ClipConfig = field(default_factory=ClipConfig)
    mv: MVConfig = field(default_factory=MVConfig)
    discover: DiscoverConfig | None = None
    mqtt: MQTTConfig | None = None   # broker for battery cameras' own motion alerts (wake_on_motion)

    @property
    def model(self) -> str:
        return Path(self.onnx_model if self.backend == "onnx" else self.hef).stem


def expand(s: str) -> str:
    """${VAR} -> the environment variable, so camera credentials come from a Secret, not the config file.

    Inside the user:password part of an rtsp:// URL the value is URL-encoded (a password may hold @ or /).
    """
    out, pos = [], 0
    for m in re.finditer(r"\$\{(\w+)\}", s):
        v = os.environ.get(m.group(1))
        if v is None:
            raise ValueError(f"environment variable {m.group(1)} is not set (used in a camera URL)")
        rest = s[m.end():]
        in_userinfo = "://" in s[:m.start()] and "@" in rest.split("/", 1)[0]
        out += [s[pos:m.start()], urllib.parse.quote(v, safe="") if in_userinfo else v]
        pos = m.end()
    return "".join(out) + s[pos:]


def load(path: str | os.PathLike, run_discovery: bool = True) -> Config:
    raw = tomllib.loads(Path(path).read_text())
    disc = DiscoverConfig(**raw.pop("discover")) if "discover" in raw else None
    cams = [Camera(**c) for c in raw.pop("camera", [])]
    if disc is not None and run_discovery:
        from .discover import discover, to_toml
        have = {c.name for c in cams}
        found = [f for f in discover(disc) if f.name not in have]
        for blk in tomllib.loads(to_toml(found, disc.fps, main=disc.main)).get("camera", []):
            cams.append(Camera(**blk))
    for c in cams:
        c.url, c.main_url = expand(c.url), expand(c.main_url)
    if not cams:
        raise ValueError(f"{path}: no cameras: add [[camera]] blocks, or a [discover] section that finds some")
    if len({c.name for c in cams}) != len(cams):
        raise ValueError(f"{path}: camera names must be unique")
    pol = raw.pop("events", {})
    if "labels" in pol:
        pol["labels"] = frozenset(pol["labels"])
    nats = raw.pop("nats", {})
    model = raw.pop("model", {})
    if "slots" in model:
        model["tier1_slots"] = model.pop("slots")
    if "slot_max_s" in model:
        model["slot_max_s"] = model.pop("slot_max_s")
    for k in ("backlog_s", "backlog_mb", "catchup"):     # [model] backlog_s = 20 ... -> tier1_backlog_s
        if k in model:
            model[f"tier1_{k}"] = model.pop(k)
    snap = raw.pop("snapshot", {})
    gate_raw = dict(raw.pop("gate", {}))
    # [gate.camera.<name>]: per-camera overrides by name, so discovered cameras can be tuned too
    per_camera = gate_raw.pop("camera", {})
    gate = GateConfig(**gate_raw)
    clips = ClipConfig(**raw.pop("clips", {}))
    mv = MVConfig(**raw.pop("mv", {}))
    mqtt = None
    if "mqtt" in raw:
        mq = dict(raw.pop("mqtt"))
        for k in ("url", "username", "password"):
            if k in mq:
                mq[k] = expand(str(mq[k]))
        mqtt = MQTTConfig(**mq)
    cfg = Config(
        site=raw.pop("site"),
        cameras=cams,
        policy=EventPolicy(**pol),
        gate=gate,
        clips=clips,
        mv=mv,
        discover=disc,
        mqtt=mqtt,
        **{k: v for k, v in raw.items()},
        **{f"nats_{k}" if k in ("url", "embedded", "embedded_bin", "embedded_dir") else k: v
           for k, v in nats.items()},
        **model,
        **{f"snapshot_{k}": v for k, v in snap.items()},
    )
    from .detectors import BACKENDS
    if cfg.backend not in BACKENDS:
        raise ValueError(f"{path}: model.backend must be one of {BACKENDS}, not {cfg.backend!r}")
    if cfg.backend == "onnx" and not cfg.onnx_model:
        raise ValueError(f"{path}: model.backend = \"onnx\" needs model.onnx_model (a .onnx file)")
    no_mqtt = [c.name for c in cams if c.wakes and c.wake_on_motion and mqtt is None]
    if no_mqtt:
        log.warning("%s: %s: wake_on_motion needs an [mqtt] section (the bridge's broker); "
                    "waking on the schedule only", path, ", ".join(no_mqtt))
    names = {c.name for c in cams}
    for name in per_camera:
        if name not in names:
            log.warning("%s: [gate.camera.%s]: no such camera (not found this start?)", path, name)
    for c in cams:
        c.gate = {**per_camera.get(c.name, {}), **c.gate}
        c.site = c.site or cfg.site
        if not c.site.replace("-", "").replace("_", "").isalnum():
            raise ValueError(f"camera {c.name}: site {c.site!r} must be letters, digits, - and _")
        c.gate_config(gate)  # validate overrides now, not when the camera starts
        if not c.name.replace("-", "").replace("_", "").isalnum():
            raise ValueError(f"camera name {c.name!r}: use letters, digits, - and _ (it becomes a NATS subject token)")
    return cfg


def resolve_codecs(cfg: Config, detect=None) -> None:
    """Replace codec = "auto" (and main_codec = "auto") with what each stream carries: the camera's SDP
    (RTSP DESCRIBE) or the test file's sample entry. Run once at startup, before the pipelines are
    built: the Tier 0 depayloader and parser, the Tier 1 slots, clips and the motion-vector probe all
    follow the codec. A stream that cannot be asked (camera offline) falls back to h264, with a warning
    to set the codec in the config."""
    if detect is None:
        from .discover import stream_codec as detect
    for c in cfg.cameras:
        for attr, url in (("codec", c.url), ("main_codec", c.main_url)):
            if getattr(c, attr) != "auto":
                continue
            found = detect(url) if url else None
            if found is None and attr == "main_codec":
                found = c.codec      # not reachable: assume the main stream matches the sub-stream
            elif found is None:
                found = "h264"
                log.warning("%s: codec = auto, but the stream could not be asked (offline?); assuming h264. "
                            "Set codec = \"h264\" or \"h265\" in the config if that is wrong", c.name)
            else:
                log.info("%s: %s is %s", c.name, "main stream" if attr == "main_codec" else "stream", found)
            setattr(c, attr, found)
