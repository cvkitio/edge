"""cvkit-console: review captured events, edit what to watch for, and keep an eye on storage.

A small web app next to cvkit-verify on nas01 (same image, its own Deployment), reached over the tailnet only
(``tailscale serve`` on nas01; see deploy/README in this component). Everything comes from NATS:

  Events    every Tier 1 start event and its Tier 2 verdict (hub stream VERIFIED: events.verified.>, alerts.>),
            replayed into memory at start and followed live. Snapshots come from the hub DETECT stream.
            Review marks (false alarm / correct, with a note) live in KV ``cvkit_console``.
  Analytics the funnel (motion -> Hailo -> cloud -> alerts), what the cloud model costs, and how well the Hailo does
            alone. The cloud on/off switch is KV ``cvkit_verify.cloud`` (cvkit-verify applies it within 15 s).
  Rules     the alert rules in KV ``cvkit_verify.rules``; cvkit-verify reloads them within a minute.
  Storage   JetStream streams on the hub and on every edge box (through its JetStream domain over the leaf
            link), emd clip storage from each emd-agent's metrics, and free space on nas01's data disk.
            Over ``warn_pct`` of a limit, it alerts the configured sinks (once a day per item).
  Health    leaf links to the hub, and when each camera last produced an event.

It also runs straight against one edge box's own NATS (deploy/k8s-site.yaml), with no hub and no cvkit-verify:
set ``detect_stream`` to the edge's stream (``EDGE_DETECT``) and leave ``verified_stream`` empty, or name one that
doesn't exist. Events then come from the Tier 1 start events themselves (state ``edge``: detected, not checked),
the cloud switch is hidden and the rules are shown as configured.

  role = "owner"       everything (the default)
  role = "reviewer"    view everything and mark events correct / false alarm, nothing else: every other write
                       answers 403 and the page hides those controls
  role = "viewer"      read-only, for the public demo: every write answers 403 (review marks too), and so do the
                       super-resolution zoom and the registered-devices list; the page hides those controls
  sites = ["a", "b"]   only these sites' events, cameras and analytics (default: every site)

  cvkit-console -c /etc/cvkit-verify/config.toml       (the [console] table; see deploy/k8s.yaml)
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import logging
import os
import re
import shutil
import time
import tomllib
from collections import OrderedDict, defaultdict
from zoneinfo import ZoneInfo
from dataclasses import dataclass, field
from importlib import resources

import aiohttp
import nats
from aiohttp import web
from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy

from . import fcm, names, superres
from .vision import FAMILY
from .alerts import Alerter, dump_rules, parse_rules
from .service import parse_cloud

log = logging.getLogger("cvkit_console")


@dataclass
class Edge:
    name: str
    site: str = ""                         # the site its cameras belong to
    domain: str = ""                       # JetStream domain of its leaf node ("" = none)
    streams: list[str] = field(default_factory=list)
    metrics: str = ""                      # emd-agent Prometheus endpoint (clip storage)
    clip_limit_bytes: int = 0              # emd [disk] max_bytes_per_camera x cameras


@dataclass
class ConsoleConfig:
    nats_url: str = "nats://nats.cvkit:4222"
    nats_monitor: str = "http://nats.cvkit:8222"
    listen: str = "0.0.0.0:8080"
    verified_stream: str = "VERIFIED"
    detect_stream: str = "DETECT"
    verify_kv: str = "cvkit_verify"
    kv_bucket: str = "cvkit_console"
    tz: str = "Australia/Hobart"
    warn_pct: float = 80.0
    check_every_s: float = 600.0
    max_events: int = 200_000
    disks: dict[str, str] = field(default_factory=dict)   # label -> mounted path
    edges: list[Edge] = field(default_factory=list)
    config_rules: list[dict] = field(default_factory=list)   # [[alert]] tables: in force until KV has rules
    fallback_model: str = ""                                  # cvkit-verify's `fallback`
    count_batch: int = 500          # DETECT events per fetch when counting for the analytics
    count_pause_s: float = 0.2
    app_dir: str = "/host/srv-data/cvkit/viewer-web"   # the viewer app's web build (cvkitio/viewer tool/deploy-web.sh)
    role: str = "owner"             # owner | reviewer | viewer (see the module doc)
    sites: list[str] = field(default_factory=list)   # show only these sites ([] = all)
    nats_label: str = "nas01 hub"   # what the Storage tab calls the server it's connected to


def load(path: str) -> ConsoleConfig:
    d = tomllib.load(open(path, "rb")) if path and os.path.exists(path) else {}
    c = dict(d.get("console", {}))
    edges = [Edge(**e) for e in c.pop("edge", [])]
    cfg = ConsoleConfig(**{k: v for k, v in c.items() if k in ConsoleConfig.__dataclass_fields__})
    cfg.nats_url = c.get("nats_url", d.get("nats_url", cfg.nats_url))
    cfg.tz = c.get("tz", d.get("tz", cfg.tz))
    cfg.edges = edges
    cfg.config_rules = list(d.get("alert", []))
    cfg.fallback_model = str(d.get("fallback", ""))
    if cfg.role not in ROLES:
        raise ValueError(f"[console] role must be one of {', '.join(ROLES)}, not {cfg.role!r}")
    cfg.sites = [str(x) for x in cfg.sites]
    return cfg


ROLES = ("owner", "reviewer", "viewer")
# The only write a reviewer may make: a review mark on an event.
REVIEWER_WRITES = re.compile(r"^/api/events/[A-Za-z0-9_-]{1,64}/review$")
# Reads a viewer (the public demo) may not make: super-resolution of people in public footage (privacy, and it
# costs CPU per click) and the push devices registered on this console.
VIEWER_DENIED_READS = re.compile(r"^/api/(snapshot/[^/]+/zoom|devices(/.*)?)$")


def detect_event(doc: dict) -> dict | None:
    """A Tier 1 start event (cvkit.detect.v1) in the shape of a verified event, for a console with no cvkit-verify.

    State ``edge``: the edge detector reported it and nothing checked it.
    """
    if doc.get("kind") != "start" or not doc.get("event_id"):
        return None
    return {"schema": "cvkit.verified.v1", "event_id": doc["event_id"], "site": doc.get("site", ""),
            "camera": doc.get("camera", ""), "edge": doc.get("edge"), "ts": doc.get("ts", ""),
            "claim": {"label": doc.get("label", ""), "confidence": doc.get("max_confidence", doc.get("confidence")),
                      "bbox": doc.get("bbox"), "model": doc.get("model")},
            "mode": "edge", "status": "edge", "reason": "", "real": None, "verdict": None, "model": None,
            "cost": 0, "dedupe_of": None, "snapshot": doc.get("snapshot")}


def prom_values(text: str, name: str) -> list[float]:
    """Every sample of one Prometheus metric (any labels)."""
    out = []
    for line in text.splitlines():
        m = re.match(rf"^{re.escape(name)}(\{{[^}}]*\}})?\s+([0-9.eE+-]+)", line)
        if m:
            out.append(float(m.group(2)))
    return out


class Index:
    """Verified events and alerts in memory, newest last. Small: ~1 KB an event."""

    def __init__(self, cap: int):
        self.cap = cap
        self.events: dict[str, dict] = {}
        self.order: list[str] = []
        self.alerts: dict[str, dict] = {}
        self.fallback = ""        # cvkit-verify's fallback model, to label events from before fallback_from existed
        self.sites: set[str] = set()   # keep only these sites' events (empty = all)

    def add(self, subject: str, doc: dict) -> None:
        eid = doc.get("event_id")
        if not eid:
            return
        parts = subject.split(".")
        site = doc.get("site") or (parts[1] if subject.startswith("alerts.") and len(parts) > 1 else "")
        if self.sites and site not in self.sites:
            return
        if subject.startswith("alerts."):
            self.alerts[eid] = doc
            return
        if "fallback_from" not in doc and self.fallback and doc.get("model") == self.fallback:
            doc["fallback_from"] = "the primary model"
        if eid not in self.events:
            self.order.append(eid)
        self.events[eid] = doc
        if len(self.order) > self.cap:
            for old in self.order[: len(self.order) - self.cap]:
                self.events.pop(old, None)
                self.alerts.pop(old, None)
            del self.order[: len(self.order) - self.cap]

    def query(self, *, site: str = "", camera: str = "", label: str = "", status: str = "", review: str = "",
              since: str = "", until: str = "", before: str = "", limit: int = 100,
              reviews: dict[str, dict] | None = None) -> tuple[list[dict], bool]:
        reviews = reviews or {}
        out, more = [], False
        seen_before = not before
        for eid in reversed(self.order):
            if not seen_before:
                seen_before = eid == before
                continue
            d = self.events[eid]
            if (site and d.get("site") != site) or (camera and d.get("camera") != camera):
                continue
            lab = (d.get("verdict") or {}).get("label") or (d.get("claim") or {}).get("label", "")
            if label and label not in (lab, (d.get("claim") or {}).get("label")):
                continue
            st = state_of(d, eid in self.alerts)
            if status and status != st and not (status == "real" and st == "alert"):
                continue
            rv = reviews.get(eid, {}).get("mark", "")
            if review and (review != rv and not (review == "none" and not rv)):
                continue
            ts = d.get("ts", "")
            if since and ts < since:
                break
            if until and ts > until:
                continue
            if len(out) >= limit:
                more = True
                break
            out.append({**d, "state": st, "alert": self.alerts.get(eid), "review": reviews.get(eid)})
        return out, more


def thumbnail(jpeg: bytes, width: int) -> bytes:
    """A smaller JPEG for list views (event cards are ~260 px wide; the snapshot is 960)."""
    import io
    from PIL import Image
    im = Image.open(io.BytesIO(jpeg))
    if im.width <= width:
        return jpeg
    im = im.convert("RGB").resize((width, max(1, round(im.height * width / im.width))), Image.LANCZOS)
    out = io.BytesIO()
    im.save(out, "JPEG", quality=75, optimize=True)
    return out.getvalue()


def state_of(d: dict, alerted: bool) -> str:
    """alert | real | rejected | hailo (cloud off: the Hailo decided) | unverified (the model couldn't be asked)
    | edge (no cvkit-verify: the edge detector's own event)."""
    if alerted:
        return "alert"
    if d.get("real") is True:
        return "real"
    if d.get("real") is False:
        return "rejected"
    st = d.get("status")
    return st if st in ("hailo", "edge") else "unverified"


NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
STAGES = ("motion", "hailo", "real", "rejected", "unverified", "hailo_only", "alerts")


def _epoch(ts) -> float | None:
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        return dt.datetime.fromisoformat(str(ts)).timestamp()
    except ValueError:
        return None


class Counts:
    """Hourly counts per site, camera and pipeline stage, for the analytics charts.

    Tier 0 (motion gate opens) and Tier 1 (Hailo start events) come from the hub's DETECT stream; the Tier 2
    stages (real / rejected / unverified) and alerts are counted from the Index when asked, since it already
    holds every verified event. Memory: one int per (site, camera, stage, hour) with activity.
    """

    def __init__(self, sites: list[str] | None = None):
        self.n: dict[tuple[str, str, str, int], int] = defaultdict(int)
        self.labels: dict[tuple[str, str, str], int] = defaultdict(int)   # (site, camera, label) -> Hailo starts
        self.sites = set(sites or [])

    def add(self, subject: str, doc: dict) -> None:
        parts = subject.split(".")
        if len(parts) < 4:
            return
        kind, site, cam = parts[1], parts[2], parts[3]
        if self.sites and site not in self.sites:
            return
        if kind == "motion" and doc.get("kind") == "open":
            stage = "motion"
        elif kind == "detect" and doc.get("kind") == "start":
            stage = "hailo"
            self.labels[(site, cam, str(doc.get("label", "")))] += 1
        else:
            return
        t = _epoch(doc.get("ts"))
        if t is not None:
            self.n[(site, cam, stage, int(t // 3600) * 3600)] += 1


def snapshot_bbox(headers) -> list[float] | None:
    """The box drawn on a snapshot, from its Cvkit-Bbox header (edge builds from 7 Dec on)."""
    raw = (headers or {}).get("Cvkit-Bbox")
    try:
        b = json.loads(raw) if raw else None
    except ValueError:
        return None
    return [float(v) for v in b] if isinstance(b, list) and len(b) == 4 else None


class Console:
    def __init__(self, cfg: ConsoleConfig):
        self.cfg = cfg
        self.index = Index(cfg.max_events)
        self.index.fallback = cfg.fallback_model
        self.index.sites = set(cfg.sites)
        self.events_from = "verified"   # or "detect": no VERIFIED stream here (an edge's own NATS), see connect()
        self.vkv = None                 # KV cvkit_verify (rules, cloud): absent where cvkit-verify never ran
        self.reviews: dict[str, dict] = {}
        self.storage: dict = {"items": [], "checked": None}
        self.alerter = Alerter([], cfg.tz)
        self.warned: dict[str, str] = {}   # item -> date last warned
        self.http: aiohttp.ClientSession | None = None
        self.counts = Counts(cfg.sites)
        self.edge_status: dict[tuple[str, str], dict] = {}   # (site, edge) -> last edge.status heartbeat
        self.zooms: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
        self.clip_cache: OrderedDict[str, bytes] = OrderedDict()
        self.thumbs: OrderedDict[tuple[str, int], bytes] = OrderedDict()   # (event id, width) -> small JPEG
        self.fcm = fcm.FCM.from_env()
        self.names: dict[str, str] = {}   # "<site>.<camera>" -> friendly name (KV cvkit_cameras)
        self.verify_status: dict = {}   # cvkit-verify's last verify.status (spend today, budget, cloud setting)

    # -- NATS ----------------------------------------------------------------
    async def connect(self) -> None:
        self.nc = await nats.connect(self.cfg.nats_url, name="cvkit-console", max_reconnect_attempts=-1)
        self.js = self.nc.jetstream()
        try:
            self.kv = await self.js.key_value(self.cfg.kv_bucket)
        except Exception:  # noqa: BLE001
            self.kv = await self.js.create_key_value(bucket=self.cfg.kv_bucket, history=5,
                                                     description="cvkit-console review marks")
        try:
            self.vkv = await self.js.key_value(self.cfg.verify_kv)
        except Exception:  # noqa: BLE001  no cvkit-verify on this server: rules come from the config, no cloud switch
            self.vkv = None
        try:
            self.push_kv = await self.js.key_value(fcm.BUCKET)
        except Exception:  # noqa: BLE001
            self.push_kv = await self.js.create_key_value(bucket=fcm.BUCKET, history=1,
                                                          description="viewer app devices for push")
        await self.load_reviews()
        self.names_kv = await names.bucket(self.js)
        self.names = await names.load(self.names_kv)
        if self.cfg.verified_stream:
            try:
                await self.js.stream_info(self.cfg.verified_stream)
            except Exception:  # noqa: BLE001
                log.warning("stream %s not found: events come from %s (Tier 1, unchecked)",
                            self.cfg.verified_stream, self.cfg.detect_stream)
                self.events_from = "detect"
        else:
            self.events_from = "detect"
        if self.events_from == "verified":
            for subj in ("events.verified.>", "alerts.>"):
                await self.js.subscribe(subj, stream=self.cfg.verified_stream, ordered_consumer=True,
                                        cb=self._on_msg, config=ConsumerConfig(deliver_policy=DeliverPolicy.ALL))
        await self.nc.subscribe("edge.status.>", cb=self._on_status)
        await self.nc.subscribe("verify.status", cb=self._on_verify_status)
        asyncio.create_task(self._count_detect())

    async def _count_detect(self) -> None:
        """Count Tier 0/1 events from DETECT for the analytics, gently.

        DETECT is mostly snapshot JPEGs. Replaying it with push consumers (one per subject, all at once) made the
        hub's nats-server load every block and get OOM-killed, so this is one pull consumer filtered to events.>
        (no snapshots), fetched in small batches with a pause between them, resuming by sequence after errors.
        """
        last_seq, sub = 0, None
        while True:
            try:
                if sub is None:
                    cfg = ConsumerConfig(ack_policy=AckPolicy.NONE, inactive_threshold=600, max_ack_pending=-1,
                                         deliver_policy=DeliverPolicy.BY_START_SEQUENCE if last_seq else DeliverPolicy.ALL,
                                         opt_start_seq=last_seq + 1 if last_seq else None)
                    sub = await self.js.pull_subscribe("events.>", stream=self.cfg.detect_stream, config=cfg)
                try:   # events straight from DETECT should show within seconds; counts alone can wait
                    msgs = await sub.fetch(self.cfg.count_batch, timeout=2 if self.events_from == "detect" else 10)
                except nats.errors.TimeoutError:
                    continue
                for m in msgs:
                    last_seq = m.metadata.sequence.stream
                    try:
                        doc = json.loads(m.data)
                    except ValueError:
                        continue
                    self.counts.add(m.subject, doc)
                    if self.events_from == "detect" and m.subject.startswith("events.detect."):
                        self.add_detect(m.subject, doc)
                await asyncio.sleep(self.cfg.count_pause_s)
            except Exception as ex:  # noqa: BLE001  server restarted, consumer gone: start again after last_seq
                log.warning("DETECT counting: %s; resuming after seq %d", type(ex).__name__, last_seq)
                sub = None
                await asyncio.sleep(10)

    def add_detect(self, subject: str, doc: dict) -> None:
        """A Tier 1 event as the console's event (no cvkit-verify): starts add one, ends update its score."""
        ev = detect_event(doc)
        if ev is not None:
            self.index.add(subject, ev)
        elif doc.get("kind") == "end" and doc.get("event_id") in self.index.events:
            claim = self.index.events[doc["event_id"]].get("claim") or {}
            if doc.get("max_confidence") is not None:
                claim["confidence"] = doc["max_confidence"]
            if doc.get("snapshot"):
                self.index.events[doc["event_id"]]["snapshot"] = doc["snapshot"]

    def site_ok(self, site: str) -> bool:
        return not self.cfg.sites or site in self.cfg.sites

    async def _on_status(self, m) -> None:
        try:
            d = json.loads(m.data)
        except ValueError:
            return
        if not self.site_ok(str(d.get("site", ""))):
            return
        d["_received"] = time.time()
        self.edge_status[(str(d.get("site", "")), str(d.get("edge", "")))] = d

    async def _on_verify_status(self, m) -> None:
        try:
            self.verify_status = {**json.loads(m.data), "_received": time.time()}
        except ValueError:
            pass

    async def _on_msg(self, m) -> None:
        try:
            self.index.add(m.subject, json.loads(m.data))
        except ValueError:
            pass

    async def load_reviews(self) -> None:
        try:
            keys = await self.kv.keys()
        except Exception:  # noqa: BLE001  empty bucket
            keys = []
        for k in keys:
            try:
                self.reviews[k] = json.loads((await self.kv.get(k)).value)
            except Exception:  # noqa: BLE001
                continue

    async def snapshot(self, eid: str) -> bytes | None:
        m = await self._snapshot_msg(eid)
        return m.data if m else None

    async def _snapshot_msg(self, eid: str, first: bool = False):
        """The event's latest snapshot message (the track's best frame once it has ended), or its first one."""
        d = self.index.events.get(eid)
        subj = ((d or {}).get("snapshot") or {}).get("subject")
        if not subj:
            return None
        try:
            if first:
                return await self.js.get_msg(self.cfg.detect_stream, seq=1, subject=subj, next=True)
            return await self.js.get_last_msg(self.cfg.detect_stream, subj, direct=True)
        except Exception:  # noqa: BLE001  aged out of DETECT
            return None

    # -- cameras, stills, zoom ---------------------------------------------------
    def cameras(self) -> list[dict]:
        """Every camera an edge reports in its heartbeat, plus any that only appear in events, with the latest event."""
        last: dict[tuple[str, str], dict] = {}
        for eid in reversed(self.index.order):
            d = self.index.events[eid]
            k = (d.get("site", ""), d.get("camera", ""))
            if k not in last:
                st = state_of(d, eid in self.index.alerts)
                last[k] = {"event_id": eid, "ts": d.get("ts"), "state": st,
                           "label": ((d.get("verdict") or {}).get("label") if (d.get("verdict") or {}).get("label")
                                     not in (None, "", "none") else (d.get("claim") or {}).get("label"))}
        out, seen = [], set()
        now = time.time()
        for (site, edge), doc in sorted(self.edge_status.items()):
            for cam, c in sorted((doc.get("cameras") or {}).items()):
                seen.add((site, cam))
                out.append({"site": site, "edge": edge, "camera": cam, "name": names.label(self.names, site, cam), "live": True,
                            "state": c.get("state"), "fps": c.get("fps"), "gate": c.get("gate"),
                            "gate_duty": c.get("gate_duty"), "last_error": c.get("last_error"),
                            "status_age_s": round(now - doc["_received"]), "last_event": last.get((site, cam)),
                            # battery camera (cvkit-detect mode = "wake"): asleep is normal, not down
                            **({"mode": "wake", "wake": c.get("wake") or {}} if c.get("mode") == "wake" else {})})
        for e in self.cfg.edges:          # emd agents: no stills yet, listed so they aren't forgotten
            if e.metrics and self.site_ok(e.site):
                out.append({"site": e.site, "edge": e.name, "camera": f"{e.name} (emd)", "live": False,
                            "state": "see Health", "last_event": None})
        for (site, cam), ev in sorted(last.items()):
            if (site, cam) not in seen and ev.get("ts", "") >= (dt.datetime.now(dt.timezone.utc)
                                                               - dt.timedelta(days=2)).isoformat():
                out.append({"site": site, "edge": "", "camera": cam, "name": names.label(self.names, site, cam),
                            "live": False, "state": "no heartbeat",
                            "last_event": ev})
        return out

    async def live(self, site: str, camera: str, width: int) -> tuple[bytes, float, str]:
        """A still of the camera's latest keyframe, asked of its edge over NATS (edge.thumb.<site>.<camera>).
        The third value is a battery camera's wake state ("asleep": the still is from its last wake), else ""."""
        m = await self.nc.request(f"edge.thumb.{site}.{camera}", str(width).encode(), timeout=4)
        err = (m.headers or {}).get("Cvkit-Error")
        if err or not m.data:
            raise LookupError(err or "empty reply")
        return m.data, float((m.headers or {}).get("Cvkit-Ts") or 0), (m.headers or {}).get("Cvkit-Wake", "")

    async def wake(self, site: str, camera: str) -> dict:
        """Ask a battery camera's edge to wake it now (edge.wake.<site>.<camera>)."""
        m = await self.nc.request(f"edge.wake.{site}.{camera}", b"", timeout=4)
        return json.loads(m.data or b"{}")

    async def zoom(self, eid: str) -> tuple[bytes, str] | None:
        if eid in self.zooms:
            self.zooms.move_to_end(eid)
            return self.zooms[eid]
        d = self.index.events.get(eid)
        claim_bbox = ((d or {}).get("claim") or {}).get("bbox")
        m = await self._snapshot_msg(eid)
        if m is None:
            return None
        jpeg, bbox = m.data, snapshot_bbox(m.headers)
        if bbox is None:
            # Snapshots from before Cvkit-Bbox: the latest one may be the track's best frame, where the object has
            # moved on from the start box (7 Dec: the zoom showed empty ground). Use the first snapshot, which
            # matches the claim's box.
            first = await self._snapshot_msg(eid, first=True)
            if first is not None and first.data:
                jpeg = first.data
            bbox = claim_bbox
        if not jpeg or not bbox:
            return None
        res = await asyncio.get_running_loop().run_in_executor(None, superres.zoom, jpeg, bbox)
        self.zooms[eid] = res
        while len(self.zooms) > 64:
            self.zooms.popitem(last=False)
        return res

    # -- analytics ---------------------------------------------------------------
    def analytics(self, site: str = "", camera: str = "", days: float = 7, bucket: str = "hour") -> dict:
        tz = ZoneInfo(self.cfg.tz)
        now = time.time()
        start_h = int((now - days * 86400) // 3600) * 3600

        def key(t: float) -> int:      # bucket start (epoch s): the hour, or local midnight
            if bucket == "day":
                d = dt.datetime.fromtimestamp(t, tz).replace(hour=0, minute=0, second=0, microsecond=0)
                return int(d.timestamp())
            return int(t // 3600) * 3600

        keys: list[int] = []
        t = start_h
        while t <= now:
            k = key(t)
            if not keys or keys[-1] != k:
                keys.append(k)
            t += 3600
        pos = {k: i for i, k in enumerate(keys)}
        zero = lambda: {**{s: [0] * len(keys) for s in STAGES}, "cost": [0.0] * len(keys)}   # noqa: E731
        total, per_cam = zero(), defaultdict(zero)
        funnel: dict[str, dict] = defaultdict(lambda: {**{s: 0 for s in STAGES}, "correct": 0, "false_alarm": 0,
                                                       "cost": 0.0, "calls": 0})
        eff = {"cloud": defaultdict(int), "hailo": defaultdict(int)}   # see the "effectiveness" doc below
        by_label: dict[tuple[str, str], dict] = defaultdict(lambda: defaultdict(int))   # (mode, family) -> counts
        sites: set[str] = set()

        def bump(s_: str, cam: str, stage: str, t_: float, n: float = 1) -> None:
            sites.add(s_)
            if (site and s_ != site) or (camera and cam != camera) or t_ < start_h:
                return
            i = pos.get(key(t_))
            if i is None:
                return
            total[stage][i] += n
            per_cam[cam][stage][i] += n
            funnel[cam][stage] += n

        for (s_, cam, stage, h), n in self.counts.n.items():
            bump(s_, cam, stage, h, n)
        for eid in self.index.order:
            d = self.index.events[eid]
            t_ = _epoch(d.get("ts"))
            if t_ is None:
                continue
            s_, cam = d.get("site", ""), d.get("camera", "")
            st = state_of(d, False)
            bump(s_, cam, "hailo_only" if st in ("hailo", "edge") else st, t_)
            alerted = eid in self.index.alerts
            if alerted:
                bump(s_, cam, "alerts", t_)
            # Cost sits on the event that was sent to the model. Before Dec 2026 events deduped onto it carried a
            # copy of the same cost, so count only events that aren't a dedupe.
            cost = float(d.get("cost") or 0) if not d.get("dedupe_of") else 0.0
            if cost:
                bump(s_, cam, "cost", t_, cost)
            if t_ < start_h or (site and s_ != site) or (camera and cam != camera):
                continue
            if cost:
                funnel[cam]["calls"] += 1
            mark = (self.reviews.get(eid) or {}).get("mark")
            if mark:
                funnel[cam][mark] += 1
            mode = "hailo" if d.get("status") in ("hailo", "edge") else "cloud"
            e = eff[mode]
            fam = FAMILY.get((d.get("claim") or {}).get("label", ""), (d.get("claim") or {}).get("label", "") or "?")
            e["events"] += 1
            e["alerts"] += alerted
            e["cost"] += cost
            lab = by_label[(mode, fam)]
            lab["events"] += 1
            lab["cost"] += cost
            if mode == "cloud":
                if st in ("real", "rejected"):
                    e["checked"] += 1
                    e[st] += 1
                    lab["checked"] += 1
                    lab[st] += 1
                    if mark:
                        e[f"{st}_{mark}"] += 1        # real_correct, real_false_alarm, rejected_correct, ...
                else:
                    e["unverified"] += 1
            else:
                sh = d.get("shadow") or {}
                if sh.get("real") is not None:
                    e["shadow"] += 1
                    e["shadow_real"] += bool(sh["real"])
                    lab["checked"] += 1
                    lab["real" if sh["real"] else "rejected"] += 1
                if mark:
                    e[mark] += 1
        labels = defaultdict(int)
        for (s_, cam, lab), n in self.counts.labels.items():
            if (not site or s_ == site) and (not camera or cam == camera):
                labels[lab] += n
        # days the range really covers: fewer than asked when the oldest kept event is younger
        first = (_epoch(self.index.events[self.index.order[0]].get("ts")) or now) if self.index.order else now
        span_days = max(0.25, (now - max(first, start_h)) / 86400)
        cost_total = sum(total["cost"])
        calls = sum(f["calls"] for f in funnel.values())
        alerts_cloud = eff["cloud"]["alerts"]
        vs = self.verify_status
        cost = {"total": round(cost_total, 4), "calls": calls, "days": round(span_days, 2),
                "per_day": round(cost_total / span_days, 4), "per_30_days": round(cost_total / span_days * 30, 2),
                "per_call": round(cost_total / calls, 5) if calls else None,
                # every Hailo detection while the cloud was on (deduped ones ride on one call, so this is below per_call)
                "per_detection": (round(eff["cloud"]["cost"] / eff["cloud"]["events"], 6)
                                  if eff["cloud"]["events"] else None),
                "per_1000_detections": (round(eff["cloud"]["cost"] / eff["cloud"]["events"] * 1000, 3)
                                        if eff["cloud"]["events"] else None),
                "per_alert": round(eff["cloud"]["cost"] / alerts_cloud, 4) if alerts_cloud else None,
                "per_rejection": (round(eff["cloud"]["cost"] / eff["cloud"]["rejected"], 4)
                                  if eff["cloud"]["rejected"] else None),
                "today": vs.get("spent_today"), "budget_per_day": vs.get("budget"), "model": vs.get("model"),
                "status_age_s": round(now - vs["_received"]) if vs else None,
                "note": "OpenRouter charges as reported per call; the monthly benchmark uses its own key "
                        "(capped at $10/month) and isn't included"}
        effectiveness = {
            "cloud": dict(eff["cloud"]), "hailo": dict(eff["hailo"]),
            "labels": [{"mode": m, "label": f, **dict(c)} for (m, f), c in sorted(by_label.items())],
            "doc": "cloud: of the Hailo detections the model checked, real/checked is how often the Hailo alone would "
                   "have been right. <state>_<mark> counts your review marks on them (rejected_correct = the model "
                   "rejected something real). hailo: cloud off; correct/false_alarm are your marks, shadow_real/"
                   "shadow is the sampled model check."}
        return {"bucket": bucket, "tz": self.cfg.tz, "days": days, "buckets": keys, "total": total,
                "cost": cost, "effectiveness": effectiveness, "cloud": vs.get("cloud"),
                "cameras": dict(sorted(per_cam.items())), "funnel": dict(sorted(funnel.items())),
                "labels": dict(sorted(labels.items(), key=lambda kv: -kv[1])), "sites": sorted(sites),
                "note": "motion and hailo cover the hub's DETECT retention (30 days); labels cover all of it"}

    # -- storage and health ----------------------------------------------------
    async def stream_items(self, js, where: str, names: list[str] | None) -> list[dict]:
        items = []
        try:
            infos = await js.streams_info() if names is None else [await js.stream_info(n) for n in names]
        except Exception as ex:  # noqa: BLE001  edge offline, leaf down
            return [{"where": where, "name": ", ".join(names or ["streams"]), "error": type(ex).__name__}]
        for si in infos:
            c, st = si.config, si.state
            if c.name.startswith(("KV_", "OBJ_")):   # settings buckets, not recorded data
                continue
            limit = c.max_bytes if c.max_bytes and c.max_bytes > 0 else 0
            first = None
            if st.messages:
                try:   # when the oldest kept message arrived: the growth rate is bytes over that span
                    first = (await js.get_msg(c.name, st.first_seq)).time.isoformat()
                except Exception:  # noqa: BLE001
                    pass
            items.append({"where": where, "kind": "stream", "name": c.name, "bytes": st.bytes, "limit": limit,
                          "messages": st.messages, "first": first,
                          "max_age_days": round((c.max_age or 0) / 86400, 1) or None})
        return items

    async def check_storage(self) -> dict:
        items: list[dict] = await self.stream_items(self.js, self.cfg.nats_label, None)
        for e in self.cfg.edges:
            if e.domain and e.streams:
                items += await self.stream_items(self.nc.jetstream(domain=e.domain), e.name, e.streams)
            if e.metrics:
                try:
                    async with self.http.get(e.metrics, timeout=aiohttp.ClientTimeout(total=5)) as r:
                        text = await r.text()
                    items.append({"where": e.name, "kind": "clips", "name": "emd clips",
                                  "bytes": int(sum(prom_values(text, "emd_disk_usage_bytes"))),
                                  "limit": e.clip_limit_bytes,
                                  "messages": int(sum(prom_values(text, "emd_disk_clips_total"))),
                                  "cameras": f"{int(sum(prom_values(text, 'emd_cameras_connected')))}/"
                                             f"{int(sum(prom_values(text, 'emd_cameras_total')))} connected"})
                except Exception as ex:  # noqa: BLE001
                    items.append({"where": e.name, "kind": "clips", "name": "emd clips", "error": type(ex).__name__})
        for label, path in self.cfg.disks.items():
            try:
                u = shutil.disk_usage(path)
                items.append({"where": label, "kind": "disk", "name": "disk", "bytes": u.used, "limit": u.total})
            except OSError as ex:
                items.append({"where": label, "kind": "disk", "name": "disk", "error": type(ex).__name__})
        for it in items:
            if it.get("limit") and "bytes" in it:
                it["pct"] = round(100 * it["bytes"] / it["limit"], 1)
                rate = self.growth(it)
                if rate:
                    it["per_day"] = int(rate)
                    if it["kind"] == "stream" and it.get("max_age_days"):
                        # streams drop their oldest data at max_age: they level off at rate x max_age
                        it["steady"] = int(rate * it["max_age_days"])
                    else:
                        it["days_left"] = round(max(0, it["limit"] - it["bytes"]) / rate, 1)
        self.storage = {"items": items, "checked": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
        await asyncio.to_thread(self.warn, items)
        return self.storage

    def growth(self, it: dict) -> float | None:
        """Bytes a day, from how long the stream has been filling (good enough until it hits max_age)."""
        if it.get("kind") != "stream" or not it.get("first") or not it.get("bytes"):
            return None
        first = dt.datetime.fromisoformat(it["first"])
        days = (dt.datetime.now(dt.timezone.utc) - first).total_seconds() / 86400
        return it["bytes"] / days if days >= 0.5 else None

    def warn(self, items: list[dict]) -> None:
        today = dt.date.today().isoformat()
        for it in items:
            pct = it.get("pct")
            key = f"{it['where']}/{it['name']}"
            if pct is None or pct < self.cfg.warn_pct or self.warned.get(key) == today:
                continue
            self.warned[key] = today
            text = f"{key} is {pct:.0f}% full ({it['bytes'] / 1e9:.2f} of {it['limit'] / 1e9:.2f} GB)"
            sinks = self.alerter.push("cvkit storage", text, None, {"schema": "cvkit.storage.v1", **it})
            log.warning("storage: %s (%s)", text, ",".join(sinks) or "no sinks")

    async def health(self) -> dict:
        leafs, cams = ([], []) if self.cfg.nats_monitor else (None, [])
        try:
            if not self.cfg.nats_monitor:   # no monitor port: nothing to show (an edge's own server has no leafs)
                raise LookupError
            async with self.http.get(f"{self.cfg.nats_monitor}/leafz", timeout=aiohttp.ClientTimeout(total=5)) as r:
                for lf in (await r.json()).get("leafs", []):
                    leafs.append({"name": lf.get("name"), "ip": lf.get("ip"), "rtt": lf.get("rtt"),
                                  "in_msgs": lf.get("in_msgs"), "in_bytes": lf.get("in_bytes")})
        except LookupError:
            pass
        except Exception as ex:  # noqa: BLE001
            leafs.append({"error": type(ex).__name__})
        try:
            si = await self.js.stream_info(self.cfg.detect_stream, subjects_filter="events.detect.>")
            subjects = sorted((si.state.subjects or {}).items())
        except Exception:  # noqa: BLE001
            subjects = []
        for subj, n in subjects:
            _, _, site, cam = subj.split(".", 3)
            if not self.site_ok(site):
                continue
            last = None
            try:
                m = await self.js.get_last_msg(self.cfg.detect_stream, subj, direct=True)
                last = json.loads(m.data).get("ts")
            except Exception:  # noqa: BLE001
                pass
            cams.append({"site": site, "camera": cam, "events": n, "last": last})
        agents = []
        for e in self.cfg.edges:
            if not e.metrics or not self.site_ok(e.site):
                continue
            try:
                async with self.http.get(e.metrics, timeout=aiohttp.ClientTimeout(total=5)) as r:
                    text = await r.text()
                agents.append({"edge": e.name, "connected": int(sum(prom_values(text, "emd_cameras_connected"))),
                               "total": int(sum(prom_values(text, "emd_cameras_total"))),
                               "motion_events": int(sum(prom_values(text, "emd_motion_events_total")))})
            except Exception as ex:  # noqa: BLE001
                agents.append({"edge": e.name, "error": type(ex).__name__})
        return {"leafs": leafs, "cameras": cams, "agents": agents}

    async def storage_loop(self) -> None:
        while True:
            try:
                await self.check_storage()
            except Exception:  # noqa: BLE001
                log.exception("storage check failed")
            await asyncio.sleep(self.cfg.check_every_s)

    # -- HTTP --------------------------------------------------------------------
    def app(self) -> web.Application:
        r = web.RouteTableDef()

        @r.get("/")
        async def index(_):
            html = resources.files("cvkit_verify").joinpath("console.html").read_text()
            return web.Response(text=html, content_type="text/html",
                                headers={"Cache-Control": "no-cache", "X-Frame-Options": "DENY",
                                         "Referrer-Policy": "no-referrer"})

        @r.get("/api/me")
        async def me(_):
            """What this console lets its user do, and where its events come from (the page adapts to it)."""
            return web.json_response({"role": self.cfg.role, "sites": self.cfg.sites, "events_from": self.events_from,
                                      "cloud": self.events_from == "verified" and self.vkv is not None,
                                      "leafs": bool(self.cfg.nats_monitor)})

        @r.get("/app")
        async def app_root(_):
            raise web.HTTPFound("/app/")

        @r.get("/app/{tail:.*}")
        async def viewer_app(req):
            """The viewer app (Flutter web) with SPA fallback: unknown paths get index.html so deep links work."""
            root = os.path.realpath(self.cfg.app_dir)
            tail = req.match_info["tail"]
            path = os.path.realpath(os.path.join(root, tail))
            if not path.startswith(root + os.sep) or not os.path.isfile(path):
                path = os.path.join(root, "index.html")
                if not os.path.isfile(path):
                    raise web.HTTPNotFound(text="viewer app not deployed (cvkitio/viewer tool/deploy-web.sh)")
            name = os.path.basename(path)
            fresh = name in ("index.html", "flutter_service_worker.js", "flutter_bootstrap.js", "version.json",
                             "manifest.json", "firebase-messaging-sw.js")
            return web.FileResponse(path, headers={"Cache-Control": "no-cache" if fresh else "public, max-age=3600"})

        @r.get("/api/events")
        async def events(req):
            q = req.query
            rows, more = self.index.query(site=q.get("site", ""), camera=q.get("camera", ""), label=q.get("label", ""),
                                          status=q.get("status", ""), review=q.get("review", ""),
                                          since=q.get("since", ""), until=q.get("until", ""),
                                          before=q.get("before", ""), limit=min(500, int(q.get("limit", 100))),
                                          reviews=self.reviews)
            for row in rows:
                row["camera_name"] = names.label(self.names, row.get("site", ""), row.get("camera", ""))
            return web.json_response({"events": rows, "more": more, "total": len(self.index.order)})

        @r.get("/api/facets")
        async def facets(_):
            pairs = {(d.get("site", ""), d.get("camera", "")) for d in self.index.events.values()}
            pairs |= {(c["site"], c["camera"]) for c in self.cameras() if c.get("live")}
            sites = sorted({p[0] for p in pairs if p[0]} | {e.site for e in self.cfg.edges if e.site and self.site_ok(e.site)})
            return web.json_response({"cameras": sorted({p[1] for p in pairs}), "sites": sites,
                                      "site_cameras": {s: sorted(c for (x, c) in pairs if x == s) for s in sites},
                                      "names": {f"{s}/{c}": names.label(self.names, s, c) for (s, c) in pairs
                                                if names.key(s, c) in self.names},
                                      "tz": self.cfg.tz})

        @r.get("/api/cameras")
        async def cameras(req):
            site = req.query.get("site", "")
            return web.json_response({"cameras": [c for c in self.cameras() if not site or c["site"] == site]})

        async def edge_request(subject: str, body: dict, timeout: float = 6):
            m = await self.nc.request(subject, json.dumps(body).encode(), timeout=timeout)
            err = (m.headers or {}).get("Cvkit-Error")
            if err:
                raise web.HTTPNotFound(text=err)
            return m

        @r.get("/api/debug/{site}/{camera}")
        async def debug(req):
            """What the edge detector saw and decided for one camera (kept on the edge for 15 minutes)."""
            site, cam = req.match_info["site"], req.match_info["camera"]
            if not (NAME.fullmatch(site) and NAME.fullmatch(cam)):
                raise web.HTTPBadRequest(text="bad site or camera")
            if not self.site_ok(site):
                raise web.HTTPNotFound(text="no such site here")
            try:
                since = float(req.query.get("since") or time.time() - 600)
            except ValueError:
                since = time.time() - 600
            try:
                m = await edge_request(f"edge.debug.{site}.{cam}", {"since": since})
            except (asyncio.TimeoutError, nats.errors.NoRespondersError, nats.errors.TimeoutError):
                raise web.HTTPGatewayTimeout(text="the edge box didn't answer (offline, or older software)") from None
            d = json.loads(m.data)
            d["name"] = names.label(self.names, site, cam)
            return web.json_response(d)

        @r.get("/api/events/{eid}/clip")
        async def event_clip(req):
            """The MP4 clip that covers an event, fetched from its edge box in chunks (cached for a few)."""
            eid = req.match_info["eid"]
            if eid in self.clip_cache:
                self.clip_cache.move_to_end(eid)
                data = self.clip_cache[eid]
            else:
                d = self.index.events.get(eid)
                if not d:
                    raise web.HTTPNotFound(text="unknown event")
                site, cam, t = d.get("site", ""), d.get("camera", ""), _epoch(d.get("ts")) or 0
                try:
                    m = await edge_request(f"edge.clips.{site}.{cam}", {"since": t - 300})
                    clip = next((c for c in json.loads(m.data) if eid in c.get("events", [])), None)
                    if clip is None:
                        raise web.HTTPNotFound(text="no clip for this event (recorded before clips existed, still being written, or already deleted)")
                    chunks, off = [], 0
                    while True:
                        m = await edge_request(f"edge.clip.{site}.{cam}", {"file": clip["file"], "offset": off}, timeout=15)
                        chunks.append(m.data)
                        off += len(m.data)
                        if not m.data or off >= int((m.headers or {}).get("Cvkit-Total", 0)):
                            break
                    data = b"".join(chunks)
                except (asyncio.TimeoutError, nats.errors.NoRespondersError, nats.errors.TimeoutError):
                    raise web.HTTPGatewayTimeout(text="the edge box didn't answer") from None
                self.clip_cache[eid] = data
                while len(self.clip_cache) > 8:
                    self.clip_cache.popitem(last=False)
            return web.Response(body=data, content_type="video/mp4",
                                headers={"Cache-Control": "private, max-age=86400", "Accept-Ranges": "none"})

        @r.put("/api/cameras/{site}/{camera}/name")
        async def set_name(req):
            site, cam = req.match_info["site"], req.match_info["camera"]
            if not (NAME.fullmatch(site) and NAME.fullmatch(cam)):
                raise web.HTTPBadRequest(text="bad site or camera")
            if not self.site_ok(site):
                raise web.HTTPNotFound(text="no such site here")
            name = " ".join(str((await req.json()).get("name", "")).split())[:60]
            k = names.key(site, cam)
            if name and name != cam:
                await self.names_kv.put(k, json.dumps({"name": name}).encode())
                self.names[k] = name
            else:
                try:
                    await self.names_kv.delete(k)
                except Exception:  # noqa: BLE001
                    pass
                self.names.pop(k, None)
            log.info("camera %s/%s named %r", site, cam, name)
            return web.json_response({"site": site, "camera": cam, "name": names.label(self.names, site, cam)})

        @r.get("/api/live/{site}/{camera}")
        async def live(req):
            site, cam = req.match_info["site"], req.match_info["camera"]
            if not (NAME.fullmatch(site) and NAME.fullmatch(cam)):
                raise web.HTTPBadRequest(text="bad site or camera name")
            if not self.site_ok(site):
                raise web.HTTPNotFound(text="no such site here")
            try:
                w = min(1920, max(160, int(req.query.get("w", 640))))
            except ValueError:
                w = 640
            try:
                jpeg, ts, wake = await self.live(site, cam, w)
            except Exception as ex:  # noqa: BLE001  edge offline, camera down, no responder
                raise web.HTTPServiceUnavailable(text=str(ex) or type(ex).__name__) from None
            return web.Response(body=jpeg, content_type="image/jpeg",
                                headers={"Cache-Control": "no-store", "X-Frame-Ts": f"{ts:.3f}",
                                         **({"X-Cvkit-Wake": wake} if wake else {})})

        @r.post("/api/wake/{site}/{camera}")
        async def wake(req):
            """Wake a battery camera now (owner only: each wake costs the camera battery)."""
            site, cam = req.match_info["site"], req.match_info["camera"]
            if not (NAME.fullmatch(site) and NAME.fullmatch(cam)):
                raise web.HTTPBadRequest(text="bad site or camera name")
            if not self.site_ok(site):
                raise web.HTTPNotFound(text="no such site here")
            try:
                doc = await self.wake(site, cam)
            except Exception as ex:  # noqa: BLE001  edge offline, no responder
                raise web.HTTPServiceUnavailable(text=str(ex) or type(ex).__name__) from None
            if not doc.get("ok"):
                raise web.HTTPNotFound(text=doc.get("error") or "not a battery camera")
            log.info("wake requested for %s/%s (queued=%s)", site, cam, doc.get("queued"))
            return web.json_response(doc)

        @r.get("/api/snapshot/{eid}/zoom")
        async def zoom(req):
            try:
                res = await self.zoom(req.match_info["eid"])
            except ValueError as ex:
                raise web.HTTPBadRequest(text=str(ex)) from None
            if res is None:
                raise web.HTTPNotFound(text="snapshot no longer kept")
            return web.Response(body=res[0], content_type="image/jpeg",
                                headers={"Cache-Control": "private, max-age=86400", "X-Zoom-Method": res[1]})

        @r.get("/api/analytics")
        async def analytics(req):
            q = req.query
            try:
                days = min(31.0, max(0.25, float(q.get("days", 7))))
            except ValueError:
                days = 7.0
            bucket = "day" if q.get("bucket") == "day" else "hour"
            return web.json_response(self.analytics(q.get("site", ""), q.get("camera", ""), days, bucket))

        @r.get("/api/snapshot/{eid}")
        async def snap(req):
            eid = req.match_info["eid"]
            try:
                w = int(req.query.get("w", 0))
            except ValueError:
                w = 0
            if w and (eid, w) in self.thumbs:          # small versions for event cards, cached
                self.thumbs.move_to_end((eid, w))
                jpeg = self.thumbs[(eid, w)]
            else:
                jpeg = await self.snapshot(eid)
                if jpeg is None:
                    raise web.HTTPNotFound(text="snapshot no longer kept")
                if w:
                    jpeg = await asyncio.get_running_loop().run_in_executor(None, thumbnail, jpeg, max(120, min(w, 960)))
                    self.thumbs[(eid, w)] = jpeg
                    while len(self.thumbs) > 2000:
                        self.thumbs.popitem(last=False)
            return web.Response(body=jpeg, content_type="image/jpeg",
                                headers={"Cache-Control": "private, max-age=86400"})

        @r.post("/api/events/{eid}/review")
        async def review(req):
            eid = req.match_info["eid"]
            if eid not in self.index.events:
                raise web.HTTPNotFound(text="unknown event")
            body = await req.json()
            mark = body.get("mark", "")
            if mark not in ("", "false_alarm", "correct"):
                raise web.HTTPBadRequest(text="mark must be false_alarm, correct or empty")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", eid):
                raise web.HTTPBadRequest(text="bad event id")
            key = eid
            if not mark and not body.get("note"):
                self.reviews.pop(eid, None)
                try:
                    await self.kv.delete(key)
                except Exception:  # noqa: BLE001
                    pass
                return web.json_response({})
            doc = {"mark": mark, "note": str(body.get("note", ""))[:500],
                   "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
            await self.kv.put(key, json.dumps(doc).encode())
            self.reviews[eid] = doc
            return web.json_response(doc)

        @r.get("/api/rules")
        async def get_rules(_):
            try:
                if self.vkv is None:
                    raise LookupError
                e = await self.vkv.get("rules")
                return web.json_response({"rules": json.loads(e.value), "revision": e.revision})
            except Exception:  # noqa: BLE001  not seeded yet: cvkit-verify is using its config rules
                try:
                    rules = json.loads(dump_rules(parse_rules(json.dumps(self.cfg.config_rules))))
                except (ValueError, TypeError):
                    rules = []
                return web.json_response({"rules": rules, "revision": 0, "source": "config"})

        @r.put("/api/rules")
        async def put_rules(req):
            body = await req.json()
            try:
                rules = parse_rules(json.dumps(body.get("rules")))
            except (ValueError, TypeError) as ex:
                raise web.HTTPBadRequest(text=str(ex)) from None
            await verify_kv()
            try:   # optimistic: refuse if someone else saved since this page loaded
                rev = await self.vkv.update("rules", dump_rules(rules), last=int(body.get("revision") or 0))
            except Exception:  # noqa: BLE001
                raise web.HTTPConflict(text="the rules changed since you loaded them; reload and try again") from None
            log.info("rules saved (revision %s): %s", rev, ", ".join(r.name for r in rules))
            return web.json_response({"rules": json.loads(dump_rules(rules)), "revision": rev})

        async def verify_kv():
            """KV cvkit_verify, made on the first save where cvkit-verify never ran (rules wait there for it)."""
            if self.vkv is None:
                self.vkv = await self.js.create_key_value(bucket=self.cfg.verify_kv, history=10,
                                                          description="cvkit-verify settings (model, rules)")
            return self.vkv

        @r.get("/api/cloud")
        async def get_cloud(_):
            try:
                if self.vkv is None:
                    raise LookupError
                e = await self.vkv.get("cloud")
                c, rev = parse_cloud(e.value), e.revision
            except Exception:  # noqa: BLE001  never set: on, no sampling
                c, rev = {"enabled": True, "sample_pct": 0.0}, 0
            vs = self.verify_status
            return web.json_response({**c, "revision": rev, "applied": vs.get("cloud"),
                                      "spent_today": vs.get("spent_today"), "budget": vs.get("budget"),
                                      "model": vs.get("model")})

        @r.put("/api/cloud")
        async def put_cloud(req):
            try:
                c = parse_cloud(json.dumps(await req.json()))
            except (ValueError, TypeError) as ex:
                raise web.HTTPBadRequest(text=str(ex)) from None
            rev = await (await verify_kv()).put("cloud", json.dumps(c).encode())
            log.info("cloud setting saved (revision %s): %s", rev, c)
            return web.json_response({**c, "revision": rev})

        async def devices() -> dict[str, dict]:
            out = {}
            try:
                keys = await self.push_kv.keys()
            except Exception:  # noqa: BLE001  none yet
                keys = []
            for k in keys:
                try:
                    out[k] = json.loads((await self.push_kv.get(k)).value)
                except Exception:  # noqa: BLE001
                    continue
            return out

        def public(k: str, d: dict) -> dict:
            return {"id": k, **{x: d.get(x) for x in ("platform", "name", "added", "last_seen")}}

        @r.get("/api/devices")
        async def list_devices(_):
            return web.json_response({"devices": [public(k, d) for k, d in (await devices()).items()],
                                      "push": bool(self.fcm)})

        @r.post("/api/devices")
        async def add_device(req):
            body = await req.json()
            token = str(body.get("token", "")).strip()
            if not (20 <= len(token) <= 4096):
                raise web.HTTPBadRequest(text="token missing or malformed")
            k = fcm.device_key(token)
            now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
            old = (await devices()).get(k, {})
            d = {"token": token, "platform": str(body.get("platform", ""))[:20], "name": str(body.get("name", ""))[:60],
                 "added": old.get("added", now), "last_seen": now}
            await self.push_kv.put(k, json.dumps(d).encode())
            log.info("device registered: %s %s", d["platform"], d["name"] or k[:8])
            return web.json_response(public(k, d))

        @r.delete("/api/devices/{key}")
        async def del_device(req):
            k = req.match_info["key"]
            if not re.fullmatch(r"[0-9a-f]{40}", k):
                raise web.HTTPBadRequest(text="bad device id")
            try:
                await self.push_kv.delete(k)
            except Exception:  # noqa: BLE001
                pass
            return web.json_response({})

        @r.post("/api/devices/test")
        async def test_push(req):
            """Send a test notification to one device (body {"token"} or {"id"}) or to all of them."""
            if not self.fcm:
                raise web.HTTPServiceUnavailable(text="push is not configured on this server (FIREBASE_SERVICE_ACCOUNT)")
            body = await req.json() if req.can_read_body else {}
            devs = await devices()
            if body.get("token"):
                devs = {fcm.device_key(body["token"]): {"token": body["token"], "name": "this device"}}
            elif body.get("id"):
                devs = {k: v for k, v in devs.items() if k == body["id"]}
            if not devs:
                raise web.HTTPNotFound(text="no registered devices")
            app = os.environ.get("APP_URL", "").rstrip("/")
            results = []
            for k, d in devs.items():
                ok, err = await asyncio.get_running_loop().run_in_executor(
                    None, self.fcm.send, d["token"], "cvkit test", "Notifications work on this device.",
                    {"kind": "test"}, app + "/settings" if app else "")
                if err == "unregistered":
                    try:
                        await self.push_kv.delete(k)
                    except Exception:  # noqa: BLE001
                        pass
                results.append({"id": k, "name": d.get("name"), "ok": ok, "error": err})
            return web.json_response({"results": results})

        @r.get("/api/storage")
        async def storage(req):
            # a viewer (public demo) can't make the console re-check every server on demand
            if (req.query.get("refresh") and self.cfg.role != "viewer") or not self.storage["checked"]:
                await self.check_storage()
            return web.json_response({**self.storage, "warn_pct": self.cfg.warn_pct})

        @r.get("/api/health")
        async def health(_):
            return web.json_response(await self.health())

        @r.get("/healthz")
        async def healthz(_):
            return web.Response(text="ok" if self.nc.is_connected else "nats down",
                                status=200 if self.nc.is_connected else 503)

        @web.middleware
        async def compress(req, handler):
            resp = await handler(req)
            ct = getattr(resp, "content_type", "") or ""
            if isinstance(resp, web.Response) and not isinstance(resp, web.FileResponse) and (
                    ct.startswith("text/") or ct == "application/json") and "gzip" in req.headers.get("Accept-Encoding", ""):
                resp.enable_compression()
            return resp

        @web.middleware
        async def role(req, handler):
            """A reviewer reads everything and writes only review marks; a viewer writes nothing. Every other write
            is refused here, so a new endpoint is closed to both unless it's added to REVIEWER_WRITES."""
            read = req.method in ("GET", "HEAD", "OPTIONS")
            if self.cfg.role == "viewer":
                if not read:
                    raise web.HTTPForbidden(text="this console is read-only")
                if VIEWER_DENIED_READS.match(req.path):
                    raise web.HTTPForbidden(text="not available on this read-only console")
            elif (self.cfg.role != "owner" and not read
                    and not (req.method == "POST" and REVIEWER_WRITES.match(req.path))):
                raise web.HTTPForbidden(text="this console is review-only: you can mark events, not change settings")
            return await handler(req)

        app = web.Application(client_max_size=1 << 20, middlewares=[role, compress])
        app.add_routes(r)
        return app

    async def run(self) -> None:
        self.http = aiohttp.ClientSession()
        await self.connect()
        asyncio.create_task(self.storage_loop())
        host, port = self.cfg.listen.rsplit(":", 1)
        runner = web.AppRunner(self.app(), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, host, int(port)).start()
        log.info("console on %s; %d event(s) loaded so far", self.cfg.listen, len(self.index.order))
        await asyncio.Event().wait()


def main() -> None:
    ap = argparse.ArgumentParser(prog="cvkit-console", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", default="/etc/cvkit-verify/config.toml")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(Console(load(a.config)).run())


if __name__ == "__main__":
    main()
