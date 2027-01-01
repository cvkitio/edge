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
  Clips     an event's clip from its edge box, fetched on demand into a disk cache (clipstore.py): HLS (sub-stream
            first, main stream as the link allows) at /api/events/<id>/hls/..., the progressive MP4 at .../clip,
            and the sub-stream of alerted events prefetched. See docs/api/clip-hls.md
  Tags      free-text tags on an event (``tags`` in its review mark), and "This is ..." to name a known subject:
            the box's crop becomes a reference picture in KV ``cvkit_subjects`` (subjects.py), and cvkit-verify
            asks the vision model to recognise that subject from then on. The owner can draw the box on the snapshot
            (a regular the detector boxed badly, or one of several in the frame) and mark a subject "don't alert"
            (my car, a neighbour's car, staff); events then show "Matched: <name>, not alerted".
  Plain-English rules  ``POST /api/rules/draft`` turns a sentence into rule edits (ruletools.py, OpenRouter, needs
            OPENROUTER_API_KEY and the config's ``model``); ``POST /api/mcp`` offers the same tools to an AI assistant
            over MCP (JSON-RPC), saving straight away. Both owner only.
  Camera names  KV ``cvkit_cameras`` (names.py): the name and a short description of each camera's view.
            ``POST /api/cameras/{site}/{camera}/describe`` sends its latest keyframe to the vision model
            (describe.py; OPENROUTER_API_KEY, ``describe_model``) for a suggested name and description, saved only
            with ``?apply=1``; ``POST /api/cameras/describe`` names every camera with no name yet. Owner only.
            ``auto_describe`` (default off) does the same for a camera when it first heartbeats, one call every
            ``describe_every_s``, within ``describe_max_usd_day`` and never once cvkit-verify's daily budget is
            used. A name a person typed always wins: only apply replaces it.
  Investigations  a case file of events (``/api/investigations``, investigations.py): attaching an event copies its
            clip (from the edge box), snapshot and verdict into KV ``cvkit_investigations`` and the object store
            ``cvkit_investigation_clips`` on the hub, kept until deleted (no max age, no TTL). Owners and reviewers
            create, attach and annotate; only an owner removes an item or deletes an investigation. Export is a zip of
            the clips, snapshots and a manifest with SHA-256s, to hand on (police, insurer).

It also runs straight against one edge box's own NATS (deploy/k8s-site.yaml), with no hub and no cvkit-verify:
set ``detect_stream`` to the edge's stream (``EDGE_DETECT``) and leave ``verified_stream`` empty, or name one that
doesn't exist. Events then come from the Tier 1 start events themselves (state ``edge``: detected, not checked),
the cloud switch is hidden and the rules are shown as configured.

  role = "owner"       everything (the default)
  role = "reviewer"    view everything and mark events correct / false alarm, nothing else: every other write
                       answers 403 and the page hides those controls; it may also open investigations and add
                       events and notes to them (deleting them is the owner's)
  role = "viewer"      read-only, for the public demo: every write answers 403 (review marks too), and so do the
                       super-resolution zoom and the registered-devices list; the page hides those controls
  sites = ["a", "b"]   only these sites' events, cameras and analytics (default: every site). Sites added in the
                       Admin tab (KV ``cvkit_sites``) join this list without a restart; with no list, every site shows
  [auth]               who may sign in and with which role (cvkit_verify/auth.py): mode = "none" (the role above for
                       everyone; the default), "oidc" (sign in with Google or Microsoft; [auth.users] maps verified
                       emails to roles and, optionally, sites) or "basic" (a proxy's basic-auth login, owner by default)
  Remove camera        owner only: DELETE /api/cameras/<site>/<camera> hides a camera that's gone (KV
                       ``cvkit_cameras_removed``) from the camera lists, pickers and events list; nothing is deleted and
                       POST .../restore brings it back. An edge still detecting it carries on: change its detect.toml
  Admin tab            owner only (hidden, and 403 for anyone else): every site's edges, leaf link, cameras and last
                       event; add a site (the edge box's files, ready to copy, and the hub side: DETECT's source and
                       the site list) or remove one. See docs/deployment/adding-a-site.md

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
import struct
import tempfile
import time
import tomllib
import urllib.parse
from collections import OrderedDict, defaultdict
from zoneinfo import ZoneInfo
from dataclasses import dataclass, field
from importlib import resources

import aiohttp
import nats
from aiohttp import web
from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy

from . import search as searchlib
from . import auth as auth_, clipstore, describe as describelib, fcm, healthhist, investigations as invlib, labelsets, mp4frames, names, ruletools, sites as sitelib, subjects as subjectlib, superres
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
    auth: auth_.AuthConfig = field(default_factory=auth_.AuthConfig)   # the [auth] table
    sites_kv: str = sitelib.BUCKET                    # sites added in the Admin tab
    hub_leaf: str = "hub.example:7422"                # Add site defaults: the hub's leaf listener as edge boxes see it,
    hub_nats: str = "nats://cvkit-detect-nats.cvkit-detect:4222"   # its NATS as a detector beside it sees it,
    detect_image: str = sitelib.DEFAULT_IMAGE         # and the cvkit-detect image an edge box runs
    assist_model: str = ""          # plain-English rules: the config's top-level `model` unless set here
    # Forget a camera, or an edge box's heartbeat, once nothing has been heard of it for this many hours, and stop
    # listing cameras whose only trace is an older event. 0 = never: on a real site a dead camera must stay on the
    # list. The public demo sets it, so cameras from a past layout (other feeds, other shards) drop off.
    forget_cameras_after_h: float = 0
    # Keep only this many hours of events in the console (0 = up to max_events). Set it to match the stream's
    # max_age, so the console doesn't list events whose snapshots and clips have gone. The demo keeps an hour.
    keep_events_h: float = 0
    viewer_zoom: bool = False       # let role "viewer" use the zooms (GET only, nothing uploaded); the demo sets it
    superres_at_once: int = 2       # super-resolutions running at once; more get 429 "busy" (CPU on a public site)
    superres_timeout_s: float = 30.0
    describe_model: str = ""        # camera names: the model cvkit-verify uses (KV cvkit_verify.model) unless set
    auto_describe: bool = False     # name and describe a camera when it first heartbeats (needs OPENROUTER_API_KEY)
    describe_every_s: float = 20.0  # at most one automatic describe call this often
    describe_max_usd_day: float = 0.5   # automatic and bulk describe calls stop for the day after this
    clip_cache_dir: str = ""        # clip files from the edges (MP4, HLS segments); default $CVKIT_CLIP_CACHE_DIR or
                                    # <tmp>/cvkit-clip-cache. Must be writable (an emptyDir in k8s)
    clip_cache_mb: float = 2000     # least recently used clip files go beyond this ($CVKIT_CLIP_CACHE_MB overrides)
    clip_inflight: int = 4          # chunk requests in flight per clip file (each up to 512 KB)
    prefetch: bool = True           # fetch the sub-stream segments of alerted / verified-real events in the background
    prefetch_min_kbps: float = 200  # ... and stop if the edge's link is slower than this
    investigations_kv: str = invlib.KV_BUCKET        # investigations (kept until deleted)
    investigations_bucket: str = invlib.OBJ_BUCKET   # their clips and snapshots (object store)
    investigation_max_bytes: int = 0  # 0: no limit of its own (the hub's JetStream file store is the limit)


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
    cfg.assist_model = cfg.assist_model or str(d.get("model", "")) or "anthropic/claude-haiku-5.5"
    if cfg.role not in ROLES:
        raise ValueError(f"[console] role must be one of {', '.join(ROLES)}, not {cfg.role!r}")
    cfg.sites = [str(x) for x in cfg.sites]
    cfg.auth = auth_.load(d.get("auth", {}))
    return cfg


ROLES = ("owner", "reviewer", "viewer")
# The only write a reviewer may make: a review mark on an event.
SEEN_BUCKET = "cvkit_camera_seen"
HIST_BUCKET = "cvkit_health_history"   # Health page charts: each edge's last 24 h (healthhist.py)
REVIEWER_WRITES = re.compile(r"^/api/(events/[A-Za-z0-9_-]{1,64}/review|superres)$")
# Reads a viewer (the public demo) may not make: the push devices registered on this console, and known subjects.
# Investigations: a reviewer may open them and add events and notes (POST/PATCH); DELETE is the owner's.
INVESTIGATION_WRITES = re.compile(r"^/api/investigations(/[a-z0-9]{6,32}(/items(/[A-Za-z0-9_-]{1,64})?)?)?$")
VIEWER_DENIED_READS = re.compile(r"^/api/(devices(/.*)?|subjects(/.*)?)$")
# Super-resolution zooms: a viewer gets them only where [console] viewer_zoom = true (the demo's footage is public
# research recordings). Off by default: on a real site that would enlarge people for anyone with a viewer login.
VIEWER_ZOOM_READS = re.compile(r"^/api/(snapshot/[^/]+/zoom|events/[^/]+/clip/zoom)$")
ZOOM_MIN_BOX = 0.06          # the smallest region (fraction of the frame) a clip zoom accepts: it's grown to this
TAG = re.compile(r"[^\x00-\x1f]{1,40}")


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

    def __init__(self, cap: int, max_age_s: float = 0):
        self.cap = cap
        self.max_age_s = max_age_s    # 0 = keep until cap; else drop events older than this (the demo keeps an hour)
        self.events: dict[str, dict] = {}
        self.order: list[str] = []
        self.alerts: dict[str, dict] = {}
        self.t: dict[str, float | None] = {}   # event id -> its ts as epoch seconds (date filters compare these)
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
            for e in doc.get("event_ids") or [eid]:   # a multi-box alert covers every box that matched its rule
                self.alerts[str(e)] = doc
            return
        if "fallback_from" not in doc and self.fallback and doc.get("model") == self.fallback:
            doc["fallback_from"] = "the primary model"
        if eid not in self.events:
            self.order.append(eid)
        self.events[eid] = doc
        self.t[eid] = _epoch(doc.get("ts"))
        if len(self.order) > self.cap:
            for old in self.order[: len(self.order) - self.cap]:
                self.events.pop(old, None)
                self.alerts.pop(old, None)
                self.t.pop(old, None)
            del self.order[: len(self.order) - self.cap]
        if self.max_age_s:
            self.trim_age()

    def trim_age(self, now: float | None = None) -> None:
        """Drop events older than max_age_s from the front (they arrive roughly in time order)."""
        if not self.max_age_s:
            return
        cut = dt.datetime.fromtimestamp((now or time.time()) - self.max_age_s, dt.timezone.utc).isoformat()
        n = 0
        while n < len(self.order) and str(self.events.get(self.order[n], {}).get("ts") or "") < cut:
            self.events.pop(self.order[n], None)
            self.alerts.pop(self.order[n], None)
            n += 1
        if n:
            del self.order[:n]

    def query(self, *, site: str = "", camera: str = "", label: str = "", status: str = "", review: str = "",
              since: str | float = "", until: str | float = "", before: str = "", limit: int = 100,
              reviews: dict[str, dict] | None = None, sites: set[str] | None = None,
              tag: str = "", hidden: set[tuple[str, str]] | None = None) -> tuple[list[dict], bool]:
        """Newest first. ``since``/``until`` (inclusive) are ISO timestamps with any UTC offset ("Z" too) or epoch
        seconds; they're compared as instants, not strings. ``hidden``: (site, camera) pairs left out (removed cameras)."""
        reviews = reviews or {}
        out, more = [], False
        t0, t1 = _bound(since), _bound(until)
        seen_before = not before
        for eid in reversed(self.order):
            if not seen_before:
                seen_before = eid == before
                continue
            d = self.events[eid]
            if (site and d.get("site") != site) or (camera and d.get("camera") != camera):
                continue
            if sites is not None and d.get("site") not in sites:
                continue
            if hidden and (d.get("site", ""), d.get("camera", "")) in hidden:
                continue
            lab = (d.get("verdict") or {}).get("label") or (d.get("claim") or {}).get("label", "")
            # a label also finds events where the model saw that family elsewhere in the frame (verdict.others)
            if label and label not in (lab, (d.get("claim") or {}).get("label")) \
                    and not ((d.get("verdict") or {}).get("others") or {}).get(label):
                continue
            st = state_of(d, eid in self.alerts)
            if status and status != st and not (status == "real" and st == "alert"):
                continue
            rv = reviews.get(eid, {}).get("mark", "")
            if review and (review != rv and not (review == "none" and not rv)):
                continue
            if tag:
                t_ = tag.lower()
                tags = [x.lower() for x in reviews.get(eid, {}).get("tags", [])]
                subj = ((d.get("verdict") or {}).get("subject") or "").lower()
                det = ((d.get("verdict") or {}).get("detail") or "").lower()
                if not any(t_ in x for x in tags) and t_ not in subj and t_ not in det:
                    continue
            if t0 is not None or t1 is not None:
                t = self.t.get(eid)
                if t is None:          # no readable time: it can't be in a date range
                    continue
                if t0 is not None and t < t0:
                    break              # events arrive in time order, so everything older follows
                if t1 is not None and t > t1:
                    continue
            if len(out) >= limit:
                more = True
                break
            out.append({**d, "state": st, "alert": self.alerts.get(eid), "review": reviews.get(eid)})
        return out, more

    def rows(self, ids: list[str], reviews: dict[str, dict] | None = None, sites: set[str] | None = None) -> list[dict]:
        """These events (e.g. the ones checked together with an event), in the shape ``query`` returns."""
        reviews = reviews or {}
        out = []
        for eid in ids:
            d = self.events.get(eid)
            if d is None or (sites is not None and d.get("site") not in sites):
                continue
            out.append({**d, "state": state_of(d, eid in self.alerts), "alert": self.alerts.get(eid),
                        "review": reviews.get(eid)})
        return out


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
        d = dt.datetime.fromisoformat(str(ts))
    except ValueError:
        return None
    if d.tzinfo is None:      # a timestamp with no offset is UTC (every producer writes UTC)
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.timestamp()


def _bound(v) -> float | None:
    """A since/until bound as epoch seconds: an ISO timestamp, epoch seconds (number or numeric string), or ""."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(v)
    except ValueError:
        pass
    t = _epoch(v)
    if t is None:
        raise ValueError(f"not a time: {v!r}")
    return t


DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def day_range(date_from: str, date_to: str, tz: str) -> tuple[float | None, float | None]:
    """Local calendar days (YYYY-MM-DD, both inclusive, either may be "") in the console's time zone, as epoch
    seconds: midnight starting ``date_from`` to the last instant before the midnight after ``date_to``. DST-safe:
    each midnight is resolved in ``tz`` on its own date, so a 23 or 25 hour day is still one whole day."""
    z = ZoneInfo(tz)

    def midnight(day: dt.date) -> float:
        return dt.datetime(day.year, day.month, day.day, tzinfo=z).timestamp()

    def parse(s: str) -> dt.date | None:
        if not s:
            return None
        if not DAY.fullmatch(s):
            raise ValueError(f"not a date (YYYY-MM-DD): {s!r}")
        return dt.date.fromisoformat(s)

    a, b = parse(date_from), parse(date_to)
    if a and b and b < a:
        raise ValueError("date_to is before date_from")
    return (midnight(a) if a else None,
            midnight(b + dt.timedelta(days=1)) - 1e-6 if b else None)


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
        self.index = Index(cfg.max_events, cfg.keep_events_h * 3600)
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
        self.zooms: OrderedDict[str, tuple[bytes, str, bytes]] = OrderedDict()   # (super-res, method, box)
        self.region_zooms: OrderedDict[tuple, tuple[bytes, str]] = OrderedDict()  # (eid, t, box) -> (super-res, method)
        self.sr_busy = 0            # super-resolutions running now (run_superres)
        self.seen: dict[tuple[str, str], dict] = {}     # (site, camera) -> first, last_hb, last_ok, state, edge
        self.seen_forgotten: set[tuple[str, str]] = set()   # dropped by forget_stale, to delete from KV
        self.seen_dirty: set[tuple[str, str]] = set()
        self.seen_kv = None
        self.hist = healthhist.History()   # edge heartbeats over time, for the Health page's charts
        self.hist_kv = None
        cache_dir = cfg.clip_cache_dir or os.environ.get("CVKIT_CLIP_CACHE_DIR") or \
            os.path.join(tempfile.gettempdir(), "cvkit-clip-cache")
        cache_mb = float(os.environ.get("CVKIT_CLIP_CACHE_MB") or cfg.clip_cache_mb)
        self.clips = clipstore.ClipStore(clipstore.DiskCache(cache_dir, int(cache_mb * 1e6)), self._edge_reply,
                                         inflight=cfg.clip_inflight)
        self.clip_metas: OrderedDict[str, dict] = OrderedDict()   # event id -> its clip's metadata from the edge
        self.prefetching: set[str] = set()
        self.prefetch_sem = asyncio.Semaphore(2)
        self.prefetch_log: list[dict] = []    # the last few prefetches, for /api/storage and tests
        self.thumbs: OrderedDict[tuple[str, int], bytes] = OrderedDict()   # (event id, width) -> small JPEG
        self.fcm = fcm.FCM.from_env()
        self.names: dict[str, str] = {}   # "<site>.<camera>" -> friendly name (KV cvkit_cameras)
        self.cam_info: dict[str, dict] = {}   # "<site>.<camera>" -> its whole record: name, description, name_source
        self.describe_queue: asyncio.Queue | None = None   # cameras to describe automatically (auto_describe)
        self.describe_tried: set[str] = set()   # queued once per run, whatever the outcome
        self.describe_day, self.describe_spent, self.describe_costs = dt.date.today(), 0.0, []
        self.removed: dict[str, dict] = {}   # "<site>.<camera>" -> {site, camera, by, at} (KV cvkit_cameras_removed)
        self.removed_kv = None
        self.subjects: dict[str, dict] = {}   # KV cvkit_subjects key -> known subject (subjects.py)
        self.subjects_kv = None
        self.verify_status: dict = {}   # cvkit-verify's last verify.status (spend today, budget, cloud setting)
        self.site_store: sitelib.SiteStore | None = None
        self.kv_sites: dict[str, dict] = {}   # sites added in the Admin tab (KV cvkit_sites)
        self.detect_domains: set[str] = set()  # JetStream domains DETECT sources ($JS.<domain>.API)
        self.inv: invlib.Investigations | None = None   # investigations (connect() opens their store)
        self.refresh_sites()

    def refresh_sites(self) -> None:
        """Which sites this console shows: the config's list merged with the Admin tab's (see sites.allowed)."""
        allowed = sitelib.allowed(self.cfg.sites, self.kv_sites)
        self.index.sites = allowed
        self.counts.sites = allowed

    async def load_names(self) -> None:
        self.cam_info = await names.load_all(self.names_kv)
        self.names = names.names_of(self.cam_info)

    def site_list(self) -> list[str]:
        """Every configured site, whether or not it has sent anything yet."""
        return sitelib.merged(self.cfg.sites, self.kv_sites)

    async def sites_loop(self) -> None:
        """Pick up sites another console (or a second replica) added, within 15 s."""
        while True:
            await asyncio.sleep(15)
            try:
                self.kv_sites = await self.site_store.load()
                self.refresh_sites()
                await self.load_names()   # names another console replica, or a script, wrote
                if self.removed_kv is not None:   # cameras removed or restored on another replica
                    self.removed = await names.load_removed(self.removed_kv)
                info = await sitelib.StreamSources(self.nc, self.cfg.detect_stream).info()
                self.detect_domains = {d for d in sitelib.source_states(info or {}) if d}
            except Exception as ex:  # noqa: BLE001  NATS restarting
                log.warning("site list: %s", type(ex).__name__)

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
        try:
            self.seen_kv = await self.js.key_value(SEEN_BUCKET)
        except Exception:  # noqa: BLE001
            self.seen_kv = await self.js.create_key_value(bucket=SEEN_BUCKET, history=1,
                                                          description="when each camera was last seen streaming")
        await self.load_seen()
        try:
            self.hist_kv = await self.js.key_value(HIST_BUCKET)
        except Exception:  # noqa: BLE001
            self.hist_kv = await self.js.create_key_value(bucket=HIST_BUCKET, history=1,
                                                          description="edge health over the last 24 h (charts)")
        await self.load_hist()
        self.names_kv = await names.bucket(self.js)
        await self.load_names()
        self.removed_kv = await names.removed_bucket(self.js)
        self.removed = await names.load_removed(self.removed_kv)
        self.subjects_kv = await subjectlib.bucket(self.js)
        self.subjects = {subjectlib.key(s["site"], s["name"]): s for s in await subjectlib.load_all(self.subjects_kv)}
        self.site_store = await sitelib.SiteStore.open(self.js, self.cfg.sites_kv)
        self.kv_sites = await self.site_store.load()
        self.refresh_sites()
        try:
            self.inv = invlib.Investigations(await invlib.NatsInvestigationStore.open(
                self.js, self.cfg.investigations_kv, self.cfg.investigations_bucket, self.cfg.investigation_max_bytes))
            await self.inv.load()
        except Exception as ex:  # noqa: BLE001  the page says investigations are unavailable; nothing else depends on them
            log.warning("investigations unavailable: %s", ex)
            self.inv = None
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
        return not self.index.sites or site in self.index.sites

    def is_removed(self, site: str, camera: str) -> bool:
        return names.key(site, camera) in self.removed

    def removed_pairs(self) -> set[tuple[str, str]]:
        return {(r["site"], r["camera"]) for r in self.removed.values()}

    def detected_by(self, site: str, camera: str) -> list[str]:
        """The edges whose latest heartbeat still lists this camera (it's still being detected there)."""
        return sorted(edge for (s_, edge), doc in self.edge_status.items()
                      if s_ == site and camera in (doc.get("cameras") or {}))

    def identity(self, req) -> dict | None:
        """Who is asking, from the session cookie (oidc) or the proxy's header (basic): {user, role, sites}."""
        a = self.cfg.auth
        if a.mode == "oidc":
            s = auth_.unsign(req.cookies.get(auth_.SESSION_COOKIE, ""), a.session_secret, "session")
            u = a.user(s.get("e", "")) if s else None   # the mapping, not the cookie, says the role: config wins
            return {"user": s["e"], "name": s.get("n", ""), "role": u.role, "sites": u.sites} if u else None
        if a.mode == "basic":
            login = req.headers.get(a.user_header, "").strip()
            if not login:
                return None
            u = a.user(login) or auth_.User(role=a.basic_role)
            return {"user": login, "role": u.role, "sites": u.sites}
        return None

    def role_of(self, req) -> str:
        """The role for this request: the signed-in person's, else the console's."""
        ident = req.get("ident") if hasattr(req, "get") else None
        if ident is None:
            ident = self.identity(req)
        return ident["role"] if ident else self.cfg.role

    def user_sites(self, req) -> set[str] | None:
        """The sites this person may see, when [auth.users] limits them (None: every site the console shows)."""
        ident = req.get("ident") if hasattr(req, "get") else None
        return set(ident["sites"]) if ident and ident.get("sites") else None

    async def _on_status(self, m) -> None:
        try:
            d = json.loads(m.data)
        except ValueError:
            return
        if not self.site_ok(str(d.get("site", ""))):
            return
        d["_received"] = time.time()
        self.edge_status[(str(d.get("site", "")), str(d.get("edge", "")))] = d
        self.note_seen(d)
        self.hist.add(d)

    def note_seen(self, d: dict) -> None:
        """Remember every camera an edge reports, and when it was last streaming (kept in KV across restarts)."""
        site, edge, now = str(d.get("site", "")), str(d.get("edge", "")), d.get("_received", time.time())
        for cam, c in (d.get("cameras") or {}).items():
            s = self.seen.setdefault((site, cam), {"first": now})
            s.update(edge=edge, last_hb=now, state=c.get("state"), fps=c.get("fps"), error=c.get("last_error") or "")
            if c.get("state") == "playing" and (c.get("fps") or 0) > 0:
                s["last_ok"] = now
                self.maybe_autodescribe(site, cam)
            self.seen_dirty.add((site, cam))

    async def load_seen(self) -> None:
        try:
            keys = await self.seen_kv.keys()
        except Exception:  # noqa: BLE001  empty bucket
            keys = []
        for k in keys:
            try:
                site, cam = k.split(".", 1)
                self.seen[(site, cam)] = json.loads((await self.seen_kv.get(k)).value)
            except Exception:  # noqa: BLE001
                continue

    def forget_cutoff(self) -> float | None:
        h = self.cfg.forget_cameras_after_h
        return time.time() - h * 3600 if h and h > 0 else None

    def forget_stale(self) -> None:
        """With forget_cameras_after_h set, drop edge heartbeats and cameras not heard of since the cutoff."""
        cut = self.forget_cutoff()
        if cut is None:
            return
        for k, doc in list(self.edge_status.items()):
            if doc.get("_received", 0) < cut:
                del self.edge_status[k]
        for k, s in list(self.seen.items()):
            if s.get("last_hb", s.get("first", 0)) < cut:
                del self.seen[k]
                self.seen_dirty.discard(k)
                self.seen_forgotten.add(k)

    async def seen_loop(self) -> None:
        """Write changed last-seen records once a minute (a heartbeat per edge every few seconds is too often)."""
        while True:
            await asyncio.sleep(60)
            self.forget_stale()
            self.index.trim_age()
            gone, self.seen_forgotten = self.seen_forgotten, set()
            for k in gone:
                try:
                    if self.seen_kv is not None:
                        await self.seen_kv.delete(f"{k[0]}.{k[1]}")
                except Exception:  # noqa: BLE001  already gone, or NATS restarting (it's dropped from memory anyway)
                    pass
            dirty, self.seen_dirty = self.seen_dirty, set()
            for k in dirty:
                if self.seen_kv is None or k not in self.seen:
                    continue
                try:
                    await self.seen_kv.put(f"{k[0]}.{k[1]}", json.dumps(self.seen[k]).encode())
                except Exception:  # noqa: BLE001  NATS restarting: try again next minute
                    self.seen_dirty.add(k)

    async def load_hist(self) -> None:
        try:
            keys = await self.hist_kv.keys()
        except Exception:  # noqa: BLE001  empty bucket
            keys = []
        for k in keys:
            try:
                self.hist.load(k, (await self.hist_kv.get(k)).value)
            except Exception:  # noqa: BLE001  one bad record must not stop the console
                log.warning("health history %s not loaded", k)

    async def hist_loop(self) -> None:
        """Save each edge's chart history every 5 minutes (2-minute resolution; ~100 kB a day per edge)."""
        while True:
            await asyncio.sleep(300)
            dirty, self.hist.dirty = self.hist.dirty, set()
            for k in dirty:
                if self.hist_kv is None:
                    continue
                try:
                    await self.hist_kv.put(k, self.hist.dump(k))
                except Exception:  # noqa: BLE001  NATS restarting: next time
                    self.hist.dirty.add(k)

    def seen_list(self) -> list[dict]:
        """Every camera ever reported, with its state now: streaming, reconnecting/stopped, or no heartbeat."""
        self.forget_stale()
        now, last_ev = time.time(), {}
        for eid in reversed(self.index.order):
            d = self.index.events[eid]
            last_ev.setdefault((d.get("site", ""), d.get("camera", "")), d.get("ts"))
        out = []
        for (site, cam), s in sorted(self.seen.items()):
            if not self.site_ok(site) or self.is_removed(site, cam):
                continue
            hb_age = now - s.get("last_hb", 0)
            status = ("no heartbeat" if hb_age > 180 else "streaming" if s.get("state") == "playing" and (s.get("fps") or 0) > 0
                      else "no frames" if s.get("state") == "playing" else s.get("state") or "unknown")
            out.append({"site": site, "camera": cam, "name": names.label(self.names, site, cam),
                        "description": self.description(site, cam), "edge": s.get("edge", ""),
                        "status": status, "last_ok": s.get("last_ok"), "last_hb": s.get("last_hb"), "first": s.get("first"),
                        "fps": s.get("fps"), "error": s.get("error", ""), "last_event": last_ev.get((site, cam))})
        return out

    async def _on_verify_status(self, m) -> None:
        try:
            self.verify_status = {**json.loads(m.data), "_received": time.time()}
        except ValueError:
            pass

    async def _on_msg(self, m) -> None:
        try:
            doc = json.loads(m.data)
        except ValueError:
            return
        self.index.add(m.subject, doc)
        if self.cfg.prefetch and (m.subject.startswith("alerts.") or
                                  (m.subject.startswith("events.verified.") and doc.get("real") is True)):
            eid = doc.get("event_id")
            t = _epoch((self.index.events.get(eid) or {}).get("ts"))
            if eid in self.index.events and t and time.time() - t < 600:   # live, not the replay at start
                self.prefetch(eid)

    # -- clips ---------------------------------------------------------------------
    async def _edge_reply(self, subject: str, body: dict, timeout: float):
        return await self.nc.request(subject, json.dumps(body).encode(), timeout=timeout)

    async def clip_meta(self, eid: str) -> dict:
        """The metadata of the clip that covers an event (cvkit.clip.v1), asked of its edge box once."""
        if eid in self.clip_metas:
            self.clip_metas.move_to_end(eid)
            return self.clip_metas[eid]
        d = self.index.events.get(eid)
        if not d:
            raise web.HTTPNotFound(text="unknown event")
        site, cam, t = d.get("site", ""), d.get("camera", ""), _epoch(d.get("ts")) or 0
        if not (NAME.fullmatch(site) and NAME.fullmatch(cam)):
            raise web.HTTPNotFound(text="no clip for this event")
        try:
            m = await self._edge_reply(f"edge.clips.{site}.{cam}", {"since": t - 300}, 6)
        except (asyncio.TimeoutError, nats.errors.NoRespondersError, nats.errors.TimeoutError):
            raise web.HTTPGatewayTimeout(text="the edge box didn't answer") from None
        if (m.headers or {}).get("Cvkit-Error"):
            raise web.HTTPNotFound(text=m.headers["Cvkit-Error"])
        try:
            clip = next((c for c in json.loads(m.data) if eid in c.get("events", [])), None)
        except (ValueError, AttributeError, TypeError):
            clip = None
        if clip is None:
            raise web.HTTPNotFound(text="no clip for this event (recorded before clips existed, still being written, or already deleted)")
        clip["_site"], clip["_camera"] = site, cam
        self.clip_metas[eid] = clip
        while len(self.clip_metas) > 2000:
            self.clip_metas.popitem(last=False)
        return clip

    async def clip_file(self, eid: str, rel: str, stream: bool = False):
        """A clip file through the cache: rel is "" for the progressive MP4, else "<rendition>/<name>" of its HLS.
        Returns the cached path, or with stream=True an async iterator of (total, bytes)."""
        meta = await self.clip_meta(eid)
        site, cam = meta["_site"], meta["_camera"]
        file = str(meta.get("file", "")) if not rel else f"{(meta.get('hls') or {}).get('dir', '')}/{rel}"
        key, subject = f"{site}/{cam}/{file}", f"edge.clip.{site}.{cam}"
        if stream:
            return self.clips.stream(key, subject, file)
        try:
            return await self.clips.get(key, subject, file)
        except clipstore.EdgeError as ex:
            raise web.HTTPNotFound(text=f"the edge box: {ex}") from None
        except (asyncio.TimeoutError, nats.errors.NoRespondersError, nats.errors.TimeoutError):
            raise web.HTTPGatewayTimeout(text="the edge box didn't answer") from None

    def prefetch(self, eid: str) -> None:
        if eid in self.prefetching:
            return
        self.prefetching.add(eid)
        t = asyncio.ensure_future(self._prefetch(eid))
        t.add_done_callback(lambda _: self.prefetching.discard(eid))

    async def _prefetch(self, eid: str, wait_s: float = 20, give_up_s: float = 300) -> None:
        """An alerted event's lowest rendition into the cache, so it plays at once when someone opens it. The clip
        is written up to post_s after the event ends, so this asks again every wait_s until it's there."""
        t0, rec = time.monotonic(), {"event": eid, "files": 0, "bytes": 0, "outcome": ""}
        while True:
            try:
                meta = await self.clip_meta(eid)
                break
            except web.HTTPNotFound:
                if time.monotonic() - t0 > give_up_s:
                    rec["outcome"] = "no clip"
                    return self._prefetched(rec)
            except Exception as ex:  # noqa: BLE001  edge offline: try again later
                if time.monotonic() - t0 > give_up_s:
                    rec["outcome"] = type(ex).__name__
                    return self._prefetched(rec)
            await asyncio.sleep(wait_s)
        rends = clipstore.renditions(meta)
        if not rends:
            rec["outcome"] = "no HLS (older edge)"
            return self._prefetched(rec)
        r = rends[0]
        async with self.prefetch_sem:
            for name in ["init.mp4"] + [s["name"] for s in r["segments"]]:
                started = time.monotonic()
                try:
                    path = await self.clip_file(eid, f"{r['name']}/{name}")
                except Exception as ex:  # noqa: BLE001
                    rec["outcome"] = f"stopped: {getattr(ex, 'text', '') or type(ex).__name__}"
                    return self._prefetched(rec)
                size, took = os.path.getsize(path), time.monotonic() - started
                rec["files"] += 1
                rec["bytes"] += size
                if name != "init.mp4" and size > 50_000 and took > 0.05 and size * 8 / took / 1000 < self.cfg.prefetch_min_kbps:
                    rec["outcome"] = f"stopped: slow link ({size * 8 / took / 1000:.0f} kbit/s)"
                    return self._prefetched(rec)
        rec["outcome"] = "done"
        self._prefetched(rec)

    def _prefetched(self, rec: dict) -> None:
        self.prefetch_log = (self.prefetch_log + [{**rec, "at": time.time()}])[-50:]
        log.info("prefetch %s: %s (%d files, %.1f MB)", rec["event"], rec["outcome"], rec["files"], rec["bytes"] / 1e6)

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
    def cameras(self, include_removed: bool = False) -> list[dict]:
        """Every camera an edge reports in its heartbeat, plus any that only appear in events, with the latest event.

        Cameras an owner removed are left out unless ``include_removed`` (then they carry ``removed``: the record)."""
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
        self.forget_stale()
        cut = self.forget_cutoff()
        since = dt.datetime.fromtimestamp(cut if cut is not None else now - 2 * 86400, dt.timezone.utc)

        def drop(c: dict) -> bool:
            rec = self.removed.get(names.key(c["site"], c["camera"]))
            if rec is None:
                return False
            c["removed"] = rec
            return not include_removed

        for (site, edge), doc in sorted(self.edge_status.items()):
            for cam, c in sorted((doc.get("cameras") or {}).items()):
                seen.add((site, cam))
                out.append({"site": site, "edge": edge, "camera": cam, "name": names.label(self.names, site, cam), "live": True,
                            "description": self.description(site, cam), "name_source": self.name_source(site, cam),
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
            if (site, cam) not in seen and ev.get("ts", "") >= max(since, dt.datetime.now(dt.timezone.utc)
                                                                   - dt.timedelta(days=2)).isoformat():
                out.append({"site": site, "edge": "", "camera": cam, "name": names.label(self.names, site, cam),
                            "description": self.description(site, cam), "name_source": self.name_source(site, cam),
                            "live": False, "state": "no heartbeat",
                            "last_event": ev})
        return [c for c in out if not drop(c)]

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

    async def run_superres(self, fn, *args):
        """Run a super-resolution in a worker thread, at most superres_at_once at a time. Past that the caller gets
        429 (try again) rather than a queue: on the public demo a crowd clicking zoom mustn't pile up CPU work. A
        run that outlasts superres_timeout_s answers 504, but still counts against the limit until it finishes."""
        if self.sr_busy >= max(1, self.cfg.superres_at_once):
            raise web.HTTPTooManyRequests(text="busy enlarging other pictures: try again in a moment",
                                          headers={"Retry-After": "5"})
        self.sr_busy += 1
        fut = asyncio.get_running_loop().run_in_executor(None, fn, *args)

        def done(_):
            self.sr_busy -= 1
        fut.add_done_callback(done)
        try:
            return await asyncio.wait_for(asyncio.shield(fut), self.cfg.superres_timeout_s)
        except asyncio.TimeoutError:
            raise web.HTTPGatewayTimeout(text="enlarging took too long: try a smaller region") from None
    # -- camera names and descriptions (describe.py) -------------------------------------------------------------
    def description(self, site: str, cam: str) -> str:
        return (self.cam_info.get(names.key(site, cam)) or {}).get("description", "")

    def name_source(self, site: str, cam: str) -> str:
        k = names.key(site, cam)
        return (self.cam_info.get(k) or {}).get("name_source") or ("user" if k in self.names else "")

    async def describe_model(self) -> str:
        """The config's ``describe_model``, else the model cvkit-verify uses now, else the plain-English one."""
        if self.cfg.describe_model:
            return self.cfg.describe_model
        try:
            m = (await self.vkv.get("model")).value.decode().strip() if self.vkv is not None else ""
        except Exception:  # noqa: BLE001  no model written yet
            m = ""
        return m or str(self.verify_status.get("model") or "") or self.cfg.assist_model

    def describe_cost_estimate(self) -> float:
        """USD a describe call costs, from this console's recent calls (about $0.0002 with a flash model)."""
        c = self.describe_costs[-20:]
        return sum(c) / len(c) if c else 0.0005

    def describe_budget_left(self) -> str:
        """Why automatic and bulk describe calls must wait ("" when they may go ahead)."""
        if self.describe_day != dt.date.today():
            self.describe_day, self.describe_spent = dt.date.today(), 0.0
        if self.describe_spent >= self.cfg.describe_max_usd_day:
            return f"describe budget of ${self.cfg.describe_max_usd_day:.2f} used today"
        vs = self.verify_status
        if vs.get("budget") and float(vs.get("spent_today") or 0) >= float(vs["budget"]):
            return "cvkit-verify's daily budget is used up"
        return ""

    async def suggest_for(self, site: str, cam: str) -> describelib.Suggestion:
        """The model's name and description for the camera's latest keyframe. Raises LookupError with no key or
        no still."""
        key = os.environ.get("OPENROUTER_API_KEY", "")
        if not key:
            raise LookupError("camera descriptions need an OpenRouter key on this console (OPENROUTER_API_KEY)")
        try:
            jpeg, _, _ = await self.live(site, cam, describelib.MAX_WIDTH)
        except Exception as ex:  # noqa: BLE001  edge offline, camera down
            raise LookupError(f"no picture from the camera: {ex or type(ex).__name__}") from None
        model = await self.describe_model()
        sug = await asyncio.get_running_loop().run_in_executor(None, lambda: describelib.suggest(key, model, jpeg))
        if self.describe_day != dt.date.today():
            self.describe_day, self.describe_spent = dt.date.today(), 0.0
        self.describe_spent += sug.cost
        if sug.ok and sug.cost:
            self.describe_costs = (self.describe_costs + [sug.cost])[-50:]
        log.info("describe %s/%s (%s, $%.5f): %s", site, cam, model, sug.cost,
                 f"{sug.name!r}" if sug.ok else sug.error)
        return sug

    async def save_suggestion(self, site: str, cam: str, sug: describelib.Suggestion, force: bool) -> dict:
        """Fold the suggestion into the camera's record (names.merge: a typed name stays unless ``force``); the
        name is made unique within the site."""
        k = names.key(site, cam)
        others = {n for kk, n in self.names.items() if kk != k and kk.startswith(site + ".")}
        rec, _ = names.merge(self.cam_info.get(k), names.unique(sug.name, others), sug.description, force,
                             setting=sug.setting, light=sug.light, described_by=sug.model,
                             described_at=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"))
        await self.names_kv.put(k, json.dumps(rec).encode())
        self.cam_info[k] = rec
        if rec["name"]:
            self.names[k] = rec["name"]
        return rec

    def maybe_autodescribe(self, site: str, cam: str) -> None:
        """Queue a streaming camera with no name and no description, once per run (``auto_describe``)."""
        k = names.key(site, cam)
        if (not self.cfg.auto_describe or self.describe_queue is None or k in self.describe_tried
                or k in self.names or k in self.cam_info):
            return
        self.describe_tried.add(k)
        self.describe_queue.put_nowait((site, cam))

    async def describe_loop(self) -> None:
        """Automatic describe: one camera at a time, ``describe_every_s`` apart, within the budgets."""
        while True:
            site, cam = await self.describe_queue.get()
            k = names.key(site, cam)
            if k in self.names or not os.environ.get("OPENROUTER_API_KEY"):
                continue
            why = self.describe_budget_left()
            if why:
                log.info("not describing %s/%s: %s", site, cam, why)
                continue
            try:
                sug = await self.suggest_for(site, cam)
                if sug.ok and k not in self.names:   # a person may have typed one meanwhile
                    await self.save_suggestion(site, cam, sug, force=False)
            except LookupError as ex:   # no still yet (nothing spent): try again at a later heartbeat
                self.describe_tried.discard(k)
                log.info("auto describe %s/%s: %s", site, cam, ex)
            except Exception as ex:  # noqa: BLE001  NATS restarting: it stays unnamed this run
                log.info("auto describe %s/%s: %s", site, cam, ex)
            await asyncio.sleep(self.cfg.describe_every_s)

    async def zoom(self, eid: str) -> tuple[bytes, str, bytes] | None:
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
        loop = asyncio.get_running_loop()
        sr, how = await self.run_superres(superres.zoom, jpeg, bbox)
        res = (sr, how, await loop.run_in_executor(None, superres.crop, jpeg, bbox))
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
        seen: dict[str, list[int]] = defaultdict(lambda: [0] * len(keys))   # what was there, per bucket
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
            if st != "rejected" and not d.get("dedupe_of"):
                v = d.get("verdict") or {}
                what = v.get("label") if v.get("label") not in (None, "", "none") else \
                    FAMILY.get((d.get("claim") or {}).get("label", ""), (d.get("claim") or {}).get("label") or "other")
                what = FAMILY.get(what, what)
                i = pos.get(key(t_))
                if i is not None:
                    seen[what][i] += 1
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
                "seen": dict(sorted(seen.items(), key=lambda kv: -sum(kv[1]))),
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
        if self.inv is not None:
            try:
                u = await self.inv.store.usage()
                items.append({"where": self.cfg.nats_label, "kind": "investigations", "name": "investigation clips",
                              "bytes": u["bytes"], "limit": u.get("limit", 0), "messages": u["objects"],
                              "note": f"kept until deleted ({len(self.inv.invs)} investigations)"})
            except Exception as ex:  # noqa: BLE001
                items.append({"where": self.cfg.nats_label, "kind": "investigations", "name": "investigation clips",
                              "error": type(ex).__name__})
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
        queues = []     # Tier 1 detection queue per edge box, from its edge.status heartbeat
        for (site, edge), doc in sorted(self.edge_status.items()):
            t1 = doc.get("tier1") or {}
            if not self.site_ok(site) or not t1:
                continue
            behind = sorted(((n, c.get("backlog_s", 0)) for n, c in (doc.get("cameras") or {}).items()
                             if c.get("backlog_frames")), key=lambda x: -x[1])
            queues.append({"site": site, "edge": edge, "slots": t1.get("slots"), "busy": t1.get("busy"),
                           "waiting": t1.get("waiting", 0), "oldest_wait_s": t1.get("oldest_wait_s", 0),
                           "backlog_frames": t1.get("backlog_frames", 0), "backlog_s": t1.get("backlog_s", 0),
                           "dropped": t1.get("dropped"), "queued_total": t1.get("denied", 0),
                           "behind": [{"camera": n, "s": s} for n, s in behind[:5]],
                           "age_s": round(time.time() - doc.get("_received", time.time()))})
        perf = []       # what each edge box is doing and what it costs, from the same heartbeat
        for (site, edge), doc in sorted(self.edge_status.items()):
            cs = list((doc.get("cameras") or {}).values())
            if not self.site_ok(site) or not cs:
                continue
            # a battery camera asleep has its gate shut by design: it would pull the motion average down
            asleep = [c.get("mode") == "wake" and c.get("state") == "asleep" for c in cs]
            duty = [c["gate_duty"] for c, sleeping in zip(cs, asleep) if not sleeping and isinstance(c.get("gate_duty"), (int, float))]
            perf.append({"site": site, "edge": edge, "cameras": len(cs), "asleep": sum(asleep),
                         "playing": sum(1 for c in cs if c.get("state") == "playing"),
                         "fps": round(sum(float(c.get("fps") or 0) for c in cs), 1),
                         "tier1_fps": round(sum(float(c.get("tier1_fps") or 0) for c in cs), 1),
                         "gate_duty": round(sum(duty) / len(duty), 3) if duty else None,
                         "model": doc.get("model"), "sys": doc.get("sys") or {},
                         "uptime_s": doc.get("uptime_s"), "published": doc.get("published"),
                         "age_s": round(time.time() - doc.get("_received", time.time()))})
        return {"leafs": leafs, "cameras": cams, "agents": agents, "queues": queues, "perf": perf,
                "seen": self.seen_list()}

    async def admin_sites(self) -> dict:
        """The Admin tab's sites table: every configured site (and any other that has sent something), with its edge
        boxes, leaf link, cameras and last event."""
        leaf_names: set[str] = set()
        leafs_from = "stream"
        if self.cfg.nats_monitor:
            try:
                async with self.http.get(f"{self.cfg.nats_monitor}/leafz", timeout=aiohttp.ClientTimeout(total=5)) as r:
                    leaf_names = {lf.get("name") for lf in (await r.json()).get("leafs", []) if lf.get("name")}
                leafs_from = "monitor"
            except Exception:  # noqa: BLE001  monitor unreachable: infer from DETECT's sources
                pass
        try:
            info = await sitelib.StreamSources(self.nc, self.cfg.detect_stream).info()
        except Exception:  # noqa: BLE001
            info = None
        srcs = sitelib.source_states(info or {})
        if info is not None:
            self.detect_domains = {d for d in srcs if d}
        last: dict[str, str] = {}
        for eid in reversed(self.index.order):
            d = self.index.events[eid]
            s_ = d.get("site", "")
            if s_ not in last:
                last[s_] = d.get("ts", "")
        names_ = self.site_list()
        seen = {s for (s, _) in self.edge_status} | set(last) | {e.site for e in self.cfg.edges if e.site}
        names_ += sorted(s for s in seen if s and s not in names_ and self.site_ok(s))
        now = time.time()
        rows = []
        for name in names_:
            rec = self.kv_sites.get(name) or {}
            cfg_edges = [e for e in self.cfg.edges if e.site == name]
            domain = self.site_domain(name)
            edges = sorted({e for (s, e) in self.edge_status if s == name} | {e.name for e in cfg_edges}
                           | ({rec["edge"]} if rec.get("edge") else set()))
            cams = []
            for (s, edge), doc in sorted(self.edge_status.items()):
                if s != name:
                    continue
                age = round(now - doc.get("_received", now))
                for cam, c in sorted((doc.get("cameras") or {}).items()):
                    cams.append({"camera": cam, "name": names.label(self.names, name, cam), "edge": edge,
                                 "state": c.get("state") if age < 120 else "no heartbeat", "fps": c.get("fps"),
                                 "last_error": c.get("last_error"), "status_age_s": age})
            src = srcs.get(domain) if domain else srcs.get(None)
            if domain:
                sn = rec.get("server_name") or f"cvkit-{name}"   # nats.conf as the Admin tab and runbook write it
                if leaf_names and sn in leaf_names:
                    leaf = "up"
                elif leaf_names and rec.get("server_name"):
                    leaf = "down"
                else:                                             # no monitor, or a server_name of its own
                    leaf = sitelib.leaf_state(src, set(), "")
            else:
                leaf = "local"     # on the hub's own NATS: no leaf link
            rows.append({"name": name, "from": "config" if name in self.cfg.sites else "admin" if rec else "seen",
                         "mode": rec.get("mode") or ("leaf" if domain else "beside"), "domain": domain,
                         "edges": edges, "leaf": leaf, "source": src, "in_detect": src is not None,
                         "cameras": cams, "last_event": last.get(name) or None,
                         "added": rec.get("added"), "by": rec.get("by"), "removable": bool(rec)})
        return {"sites": rows, "leafs_from": leafs_from, "detect_stream": self.cfg.detect_stream,
                "detect_exists": info is not None,
                "defaults": {"hub": self.cfg.hub_leaf, "hub_nats": self.cfg.hub_nats, "image": self.cfg.detect_image,
                             "labels": ["person", "car", "truck"], "all_labels": list(sitelib.LABELS)}}

    async def add_site(self, r: "sitelib.SiteRequest", by: str = "") -> dict:
        """The hub side of a new site: DETECT sources its EDGE_DETECT (option b), and it joins the site list."""
        stream = "not needed (option a: the hub's own EDGE_DETECT)"
        if r.mode == "leaf":
            stream = await sitelib.StreamSources(self.nc, self.cfg.detect_stream).add(r.domain)
        await self.site_store.put(sitelib.record(r, by))
        self.kv_sites = await self.site_store.load()
        self.refresh_sites()
        log.info("site %s added by %s (mode %s, domain %s): DETECT %s", r.name, by or "the owner", r.mode,
                 r.domain, stream)
        return {"site": r.name, "stream": stream}

    async def remove_site(self, name: str, source: bool = True) -> dict:
        rec = self.kv_sites.get(name)
        if not rec:
            raise LookupError(name)
        dropped = False
        if source and rec.get("domain"):
            dropped = await sitelib.StreamSources(self.nc, self.cfg.detect_stream).remove(rec["domain"])
        await self.site_store.delete(name)
        self.kv_sites = await self.site_store.load()
        self.refresh_sites()
        log.info("site %s removed (DETECT source %s)", name, "dropped" if dropped else "kept")
        return {"site": name, "source_dropped": dropped}

    def site_domain(self, site: str) -> str:
        """The JetStream domain of the server a site's detector uses ("" = this console's own server)."""
        rec = self.kv_sites.get(site) or {}
        d = rec.get("domain") or next((e.domain for e in self.cfg.edges if e.site == site and e.domain), "")
        # a site set up by hand (config `sites` and hub-streams.sh): DETECT sourcing a domain named after it
        return d or (site if site in self.detect_domains else "")

    async def labels_kv(self, site: str):
        """KV cvkit_labels where the site's detector reads it: the edge's own server for a linked site (through
        $JS.<domain>.API over the leaf link), else this server. Made here if the detector hasn't made it yet."""
        d = self.site_domain(site)
        js = self.nc.jetstream(domain=d, timeout=4) if d else self.js
        try:
            return await js.key_value(labelsets.BUCKET)
        except Exception:  # noqa: BLE001  not there yet (older cvkit-detect), or the link is down: try to make it
            return await js.create_key_value(bucket=labelsets.BUCKET, history=5,
                                             description="cvkit-detect labels per site and camera (cvkit-console)")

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

        STATIC = {"hls-1.7.5.light.min.js": "text/javascript"}   # vendored, see static/README.md

        @r.get("/static/{name}")
        async def static(req):
            """Vendored browser files (versioned names, so they can be cached for good)."""
            name = req.match_info["name"]
            if name not in STATIC:
                raise web.HTTPNotFound()
            return web.Response(body=resources.files("cvkit_verify").joinpath("static", name).read_bytes(),
                                content_type=STATIC[name],
                                headers={"Cache-Control": "public, max-age=31536000, immutable"})

        @r.get("/api/me")
        async def me(req):
            """What this console lets its user do, and where its events come from (the page adapts to it)."""
            us = self.user_sites(req)
            ident = req.get("ident") or {}
            return web.json_response({"role": self.role_of(req), "events_from": self.events_from,
                                      "zoom": self.role_of(req) != "viewer" or self.cfg.viewer_zoom,
                                      "sites": [x for x in self.site_list() if us is None or x in us],
                                      "cloud": self.events_from == "verified" and self.vkv is not None,
                                      "leafs": bool(self.cfg.nats_monitor), "auth": self.cfg.auth.mode,
                                      "user": ident.get("user"), "admin": self.role_of(req) == "owner" and us is None})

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

        def owner_wants_removed(req) -> bool:
            return req.query.get("include_removed") in ("1", "true") and self.role_of(req) == "owner"

        @r.get("/api/events")
        async def events(req):
            """Newest first. Dates: ``date_from``/``date_to`` (YYYY-MM-DD, inclusive, local days in the console's time
            zone) and/or ``since``/``until`` (ISO timestamps or epoch seconds); when both are given, the narrower wins.
            Removed cameras' events are left out unless an owner asks for ``include_removed=1``."""
            q = req.query
            if q.get("ids"):   # named events, e.g. those checked together with one in the dialog
                rows = self.index.rows([x for x in q["ids"].split(",") if x][:20], self.reviews, self.user_sites(req))
                for row in rows:
                    row["camera_name"] = names.label(self.names, row.get("site", ""), row.get("camera", ""))
                return web.json_response({"events": rows, "more": False, "total": len(self.index.order)})
            try:
                d0, d1 = day_range(q.get("date_from", ""), q.get("date_to", ""), self.cfg.tz)
                s0, s1 = _bound(q.get("since", "")), _bound(q.get("until", ""))
            except ValueError as ex:
                raise web.HTTPBadRequest(text=str(ex)) from None
            lo = max((x for x in (d0, s0) if x is not None), default=None)
            hi = min((x for x in (d1, s1) if x is not None), default=None)
            rows, more = self.index.query(site=q.get("site", ""), camera=q.get("camera", ""), label=q.get("label", ""),
                                          status=q.get("status", ""), review=q.get("review", ""),
                                          since=lo if lo is not None else "", until=hi if hi is not None else "",
                                          before=q.get("before", ""), limit=min(500, int(q.get("limit", 100))),
                                          reviews=self.reviews, sites=self.user_sites(req), tag=q.get("tag", "").strip(),
                                          hidden=None if owner_wants_removed(req) else self.removed_pairs())
            for row in rows:
                row["camera_name"] = names.label(self.names, row.get("site", ""), row.get("camera", ""))
            return web.json_response({"events": rows, "more": more, "total": len(self.index.order)})

        @r.get("/api/facets")
        async def facets(req):
            us = self.user_sites(req)
            pairs = {(d.get("site", ""), d.get("camera", "")) for d in self.index.events.values()}
            pairs |= {(c["site"], c["camera"]) for c in self.cameras() if c.get("live")}
            pairs -= self.removed_pairs()          # removed cameras leave the pickers
            if us is not None:
                pairs = {p_ for p_ in pairs if p_[0] in us}
            # every configured site, so a new one is in the picker before its first event
            sites = sorted({p[0] for p in pairs if p[0]} | {e.site for e in self.cfg.edges if e.site and self.site_ok(e.site)}
                           | {s for s in self.site_list() if self.site_ok(s)})
            sites = [x for x in sites if us is None or x in us]
            return web.json_response({"cameras": sorted({p[1] for p in pairs}), "sites": sites,
                                      "site_cameras": {s: sorted(c for (x, c) in pairs if x == s) for s in sites},
                                      "names": {f"{s}/{c}": names.label(self.names, s, c) for (s, c) in pairs
                                                if names.key(s, c) in self.names},
                                      "tz": self.cfg.tz})

        @r.get("/api/cameras")
        async def cameras(req):
            site, us = req.query.get("site", ""), self.user_sites(req)
            return web.json_response({"cameras": [c for c in self.cameras(include_removed=owner_wants_removed(req))
                                                  if (not site or c["site"] == site) and (us is None or c["site"] in us)]})

        def owner_only(req) -> None:
            if self.role_of(req) != "owner":
                raise web.HTTPForbidden(text="removing and restoring cameras is for owners")

        def still_detected(site: str, cam: str) -> dict:
            edges = self.detected_by(site, cam)
            return {"still_detected_by": edges,
                    "warning": (f"Still being detected by edge {', '.join(edges)}; to stop detection remove it from "
                                f"that edge's detect.toml" if edges else "")}

        @r.get("/api/cameras/removed")
        async def removed_list(req):
            """The cameras an owner removed (restorable), with the edges still detecting each."""
            owner_only(req)
            us = self.user_sites(req)
            out = [{**rec, "name": names.label(self.names, rec["site"], rec["camera"]), **still_detected(rec["site"], rec["camera"])}
                   for rec in sorted(self.removed.values(), key=lambda r_: (r_["site"], r_["camera"]))
                   if self.site_ok(rec["site"]) and (us is None or rec["site"] in us)]
            return web.json_response({"cameras": out})

        def camera_args(req) -> tuple[str, str]:
            site, cam = req.match_info["site"], req.match_info["camera"]
            if not (NAME.fullmatch(site) and NAME.fullmatch(cam)):
                raise web.HTTPBadRequest(text="bad site or camera")
            if not self.site_ok(site):
                raise web.HTTPNotFound(text="no such site here")
            return site, cam

        @r.delete("/api/cameras/{site}/{camera}")
        async def remove_camera(req):
            """Remove a camera from this console: it leaves the camera lists, pickers and the default events list.
            Nothing is deleted (events and clips age out as usual), and an edge still detecting it carries on."""
            owner_only(req)
            site, cam = camera_args(req)
            if self.removed_kv is None:
                raise web.HTTPServiceUnavailable(text="the console's NATS KV isn't ready; try again")
            k = names.key(site, cam)
            rec = self.removed.get(k) or {"site": site, "camera": cam, "by": who(req),
                                          "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
            if k not in self.removed:
                try:
                    await self.removed_kv.put(k, json.dumps(rec).encode())
                except Exception as ex:  # noqa: BLE001  NATS restarting
                    raise web.HTTPBadGateway(text=f"couldn't save ({type(ex).__name__}); nothing changed") from None
                self.removed[k] = rec
            info = still_detected(site, cam)
            log.info("camera %s/%s removed by %s%s", site, cam, who(req) or "the owner",
                     f" (still detected by {', '.join(info['still_detected_by'])})" if info["still_detected_by"] else "")
            return web.json_response({**rec, "name": names.label(self.names, site, cam), **info})

        @r.post("/api/cameras/{site}/{camera}/restore")
        async def restore_camera(req):
            owner_only(req)
            site, cam = camera_args(req)
            k = names.key(site, cam)
            if k not in self.removed:
                raise web.HTTPNotFound(text=f"{site}/{cam} isn't removed")
            try:
                await self.removed_kv.delete(k)
            except Exception as ex:  # noqa: BLE001
                raise web.HTTPBadGateway(text=f"couldn't save ({type(ex).__name__}); nothing changed") from None
            self.removed.pop(k, None)
            log.info("camera %s/%s restored by %s", site, cam, who(req) or "the owner")
            return web.json_response({"site": site, "camera": cam, "name": names.label(self.names, site, cam), "restored": True})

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

        def clip_headers(meta: dict) -> dict:
            return {"Cache-Control": "private, max-age=86400", "Accept-Ranges": "bytes",
                    "X-Clip-Start": str(meta.get("start", "")), "X-Clip-Source": str(meta.get("source", ""))}

        @r.get("/api/events/{eid}/clip")
        async def event_clip(req):
            """The progressive MP4, with HTTP range requests so the browser can seek anywhere in it (Safari needs
            them to play). Not cached yet and asked from the start: the bytes stream through as they arrive."""
            eid = req.match_info["eid"]
            meta = await self.clip_meta(eid)
            hdr = clip_headers(meta)
            rng = req.headers.get("Range", "").strip()
            key = f"{meta['_site']}/{meta['_camera']}/{meta.get('file', '')}"
            if self.clips.cache.get(key) is None and rng in ("", "bytes=0-"):
                it = await self.clip_file(eid, "", stream=True)
                resp = None
                try:
                    async for total, data in it:
                        if resp is None:
                            resp = web.StreamResponse(status=206 if rng else 200, headers={
                                **hdr, "Content-Type": "video/mp4", "Content-Length": str(total),
                                **({"Content-Range": f"bytes 0-{total - 1}/{total}"} if rng else {})})
                            await resp.prepare(req)
                        await resp.write(data)
                except clipstore.EdgeError as ex:
                    if resp is None:
                        raise web.HTTPNotFound(text=f"the edge box: {ex}") from None
                    raise   # headers are out: drop the connection, the browser retries with a Range
                except (asyncio.TimeoutError, nats.errors.NoRespondersError, nats.errors.TimeoutError):
                    if resp is None:
                        raise web.HTTPGatewayTimeout(text="the edge box didn't answer") from None
                    raise
                await resp.write_eof()
                return resp
            path = await self.clip_file(eid, "")
            return web.FileResponse(path, headers={**hdr, "Content-Type": "video/mp4"})

        @r.get("/api/events/{eid}/clip/frames")
        async def clip_frames(req):
            """Every frame's time in the clip (and which are keyframes), for frame-accurate stepping."""
            eid = req.match_info["eid"]
            meta = await self.clip_meta(eid)
            path = await self.clip_file(eid, "")
            try:
                with open(path, "rb") as fh:
                    f = mp4frames.frames(fh.read())
            except (ValueError, struct.error, IndexError, TypeError) as ex:
                raise web.HTTPUnprocessableEntity(text=f"couldn't read the clip's frame table: {ex}") from None
            return web.json_response({"start": meta.get("start"), "end": meta.get("end"), "source": meta.get("source"),
                                      "times": f["times"], "keys": f["keys"]})

        @r.get("/api/events/{eid}/clip/zoom")
        async def clip_zoom(req):
            """4x super-resolution of a region of the clip's frame at t seconds (?t=<s>&box=x0,y0,x1,y1, fractions of
            the frame). The edge box decodes that frame from the clip it holds: nothing is uploaded, so a read-only
            viewer can use it (with viewer_zoom)."""
            eid = req.match_info["eid"]
            try:
                t = round(float(req.query.get("t", "")), 2)
                x0, y0, x1, y1 = (float(v) for v in req.query.get("box", "").split(","))
                if not (0 <= t <= 3600 and all(0 <= v <= 1 for v in (x0, y0, x1, y1)) and x0 < x1 and y0 < y1):
                    raise ValueError
            except ValueError:
                raise web.HTTPBadRequest(text="need t=<seconds into the clip>&box=x0,y0,x1,y1 (0-1, x0<x1, y0<y1)") from None
            # Grow a tiny box to ZOOM_MIN_BOX about its centre (a 4x of a few pixels is noise), and keep it in frame.
            box = []
            for a, b in ((x0, x1), (y0, y1)):
                if b - a < ZOOM_MIN_BOX:
                    c = min(max((a + b) / 2, ZOOM_MIN_BOX / 2), 1 - ZOOM_MIN_BOX / 2)
                    a, b = c - ZOOM_MIN_BOX / 2, c + ZOOM_MIN_BOX / 2
                box.append((round(a, 3), round(b, 3)))
            (x0, x1), (y0, y1) = box
            key = (eid, t, x0, y0, x1, y1)
            if key in self.region_zooms:
                self.region_zooms.move_to_end(key)
                sr, how = self.region_zooms[key]
            else:
                meta = await self.clip_meta(eid)
                d = self.index.events.get(eid) or {}
                try:
                    m = await edge_request(f"edge.frame.{d.get('site', '')}.{d.get('camera', '')}",
                                           {"file": meta.get("file", ""), "t": t}, timeout=15)
                except (asyncio.TimeoutError, nats.errors.NoRespondersError, nats.errors.TimeoutError):
                    raise web.HTTPGatewayTimeout(text="the edge box didn't answer (offline, or older software)") from None
                err = (m.headers or {}).get("Cvkit-Error")
                if err or not m.data:
                    raise web.HTTPBadGateway(text=f"the edge box couldn't give that frame: {err or 'empty'}")
                loop = asyncio.get_running_loop()
                try:
                    cut = await loop.run_in_executor(None, superres.crop, m.data, [x0, y0, x1, y1])
                except ValueError as ex:      # under 8 pixels on a side
                    raise web.HTTPBadRequest(text=str(ex)) from None
                sr, how = await self.run_superres(superres.zoom, cut, [0.0, 0.0, 1.0, 1.0], superres.MAX_IN_FRAME)
                self.region_zooms[key] = (sr, how)
                while len(self.region_zooms) > 64:
                    self.region_zooms.popitem(last=False)
            return web.Response(body=sr, content_type="image/jpeg",
                                headers={"X-Zoom-Method": how, "X-Zoom-Box": f"{x0},{y0},{x1},{y1}",
                                         "Cache-Control": "private, max-age=3600"})

        async def hls_renditions(eid: str) -> tuple[dict, list[dict]]:
            meta = await self.clip_meta(eid)
            rends = clipstore.renditions(meta)
            if not rends:
                raise web.HTTPNotFound(text="this clip has no HLS (the edge box runs older software): use the clip",
                                       headers={"X-Clip-Fallback": "clip"})
            return meta, rends

        @r.get("/api/events/{eid}/hls")
        async def event_hls(req):
            """What the player needs before it starts: the renditions (lowest first) and where the clip starts.
            404 with X-Clip-Fallback: clip when the edge box only writes the progressive MP4."""
            meta, rends = await hls_renditions(req.match_info["eid"])
            top = rends[-1]["name"]
            return web.json_response({
                "master": "hls/master.m3u8", "start": (meta.get("hls") or {}).get("origin"), "mp4_start": meta.get("start"),
                "source": meta.get("source"), "events": meta.get("events", []),
                "renditions": [{"name": r["name"], "label": clipstore.label(r, r["name"] == top), "width": r["width"],
                                "height": r["height"], "bandwidth": r.get("bandwidth"), "codecs": r.get("codecs"),
                                "fps": r.get("fps"), "start": r.get("start"), "duration": r.get("duration"),
                                "playlist": f"hls/{r['name']}/index.m3u8"} for r in rends]},
                headers={"Cache-Control": "no-store"})

        M3U8 = "application/vnd.apple.mpegurl"

        @r.get("/api/events/{eid}/hls/master.m3u8")
        async def hls_master(req):
            _, rends = await hls_renditions(req.match_info["eid"])
            return web.Response(text=clipstore.master_playlist(rends), content_type=M3U8,
                                headers={"Cache-Control": "private, max-age=300"})

        @r.get("/api/events/{eid}/hls/{rendition}/{name}")
        async def hls_file(req):
            """A rendition's playlist (made here), or its init segment or a media segment (from the edge, cached)."""
            eid, rn, name = req.match_info["eid"], req.match_info["rendition"], req.match_info["name"]
            _, rends = await hls_renditions(eid)
            r = next((x for x in rends if x["name"] == rn), None)
            if r is None:
                raise web.HTTPNotFound(text="no such rendition")
            if name == "index.m3u8":
                return web.Response(text=clipstore.media_playlist(r), content_type=M3U8,
                                    headers={"Cache-Control": "private, max-age=300"})
            if name != "init.mp4" and name not in {s["name"] for s in r["segments"]}:
                raise web.HTTPNotFound(text="no such segment")
            path = await self.clip_file(eid, f"{rn}/{name}")
            return web.FileResponse(path, headers={
                "Content-Type": "video/mp4" if name == "init.mp4" else "video/iso.segment",
                "Cache-Control": "private, max-age=86400"})

        @r.post("/api/superres")
        async def superres_any(req):
            """4x super-resolution of a picture the browser cut out (a region of a paused video frame)."""
            body = await req.read()
            if not body or len(body) > 900_000:
                raise web.HTTPBadRequest(text="send one JPEG or PNG under 900 kB")
            try:
                sr, how = await self.run_superres(superres.zoom, body, [0.0, 0.0, 1.0, 1.0], superres.MAX_IN_FRAME)
            except ValueError as ex:
                raise web.HTTPBadRequest(text=str(ex)) from None
            except Exception as ex:  # noqa: BLE001  not a picture Pillow can read
                raise web.HTTPBadRequest(text=f"not a picture: {type(ex).__name__}") from None
            return web.Response(body=sr, content_type="image/jpeg",
                                headers={"X-Zoom-Method": how, "Cache-Control": "no-store"})

        @r.put("/api/cameras/{site}/{camera}/name")
        async def set_name(req):
            site, cam = req.match_info["site"], req.match_info["camera"]
            if not (NAME.fullmatch(site) and NAME.fullmatch(cam)):
                raise web.HTTPBadRequest(text="bad site or camera")
            if not self.site_ok(site):
                raise web.HTTPNotFound(text="no such site here")
            body = await req.json()
            name = " ".join(str(body.get("name", "")).split())[:60]
            k = names.key(site, cam)
            rec = names.clean(self.cam_info.get(k))
            if "description" in body:      # the owner edited the description too
                rec["description"] = " ".join(str(body.get("description") or "").split())[:300]
            # "model": the owner saved the model's suggestion as it was; anything typed is the person's own
            rec["name"], rec["name_source"] = ((name, "model" if body.get("source") == "model" else "user")
                                               if name and name != cam else ("", ""))
            if rec["name"] or rec["description"]:
                await self.names_kv.put(k, json.dumps(rec).encode())
                self.cam_info[k] = rec
            else:
                try:
                    await self.names_kv.delete(k)
                except Exception:  # noqa: BLE001
                    pass
                self.cam_info.pop(k, None)
            if rec["name"]:
                self.names[k] = rec["name"]
            else:
                self.names.pop(k, None)
            log.info("camera %s/%s named %r", site, cam, name)
            return web.json_response({"site": site, "camera": cam, "name": names.label(self.names, site, cam),
                                      "description": rec["description"], "name_source": rec["name_source"]})

        @r.post("/api/cameras/{site}/{camera}/describe")
        async def describe_one(req):
            """The vision model's name and description for the camera's view; saved only with ?apply=1, and then
            they replace whatever is there (the owner asked for it)."""
            site, cam = req.match_info["site"], req.match_info["camera"]
            if not (NAME.fullmatch(site) and NAME.fullmatch(cam)):
                raise web.HTTPBadRequest(text="bad site or camera")
            if not self.site_ok(site):
                raise web.HTTPNotFound(text="no such site here")
            try:
                sug = await self.suggest_for(site, cam)
            except LookupError as ex:
                raise web.HTTPServiceUnavailable(text=str(ex)) from None
            if not sug.ok:
                raise web.HTTPBadGateway(text=f"the model gave no usable answer: {sug.error}")
            saved = None
            if req.query.get("apply") in ("1", "true", "yes"):
                saved = await self.save_suggestion(site, cam, sug, force=True)
            return web.json_response({"site": site, "camera": cam, "suggestion": sug.to_dict(), "saved": saved,
                                      "name": names.label(self.names, site, cam),
                                      "description": self.description(site, cam)})

        @r.post("/api/cameras/describe")
        async def describe_unnamed(req):
            """Name and describe every streaming camera with no name yet (of ?site=, or every site this person sees).
            ?dry=1 only counts them and estimates the cost. Stops at the daily describe budget."""
            us, only = self.user_sites(req), req.query.get("site", "")
            todo = [(c["site"], c["camera"]) for c in self.cameras()
                    if c.get("live") and names.key(c["site"], c["camera"]) not in self.names
                    and (us is None or c["site"] in us) and (not only or c["site"] == only)]
            each = self.describe_cost_estimate()
            plan = {"count": len(todo), "cost_per_call": round(each, 6), "cost_estimate": round(each * len(todo), 4),
                    "budget_per_day": self.cfg.describe_max_usd_day, "spent_today": round(self.describe_spent, 5),
                    "available": bool(os.environ.get("OPENROUTER_API_KEY"))}
            if req.query.get("dry") in ("1", "true", "yes"):
                return web.json_response(plan)
            if not plan["available"]:
                raise web.HTTPServiceUnavailable(text="camera descriptions need an OpenRouter key on this console "
                                                      "(OPENROUTER_API_KEY)")
            sem, stopped = asyncio.Semaphore(4), []

            async def one(site, cam):
                async with sem:   # four calls at a time; the budget is checked before each
                    why = self.describe_budget_left()
                    if why:
                        stopped.append(why)
                        return site, cam, None, why
                    try:
                        return site, cam, await self.suggest_for(site, cam), ""
                    except LookupError as ex:
                        return site, cam, None, str(ex)

            done, cost = [], 0.0
            for site, cam, sug, err in await asyncio.gather(*[one(s_, c_) for s_, c_ in todo]):
                cost += sug.cost if sug else 0.0
                if sug is None or not sug.ok:
                    done.append({"site": site, "camera": cam, "error": err or sug.error})
                elif names.key(site, cam) not in self.names:   # named by a person meanwhile: keep theirs
                    rec = await self.save_suggestion(site, cam, sug, force=False)   # one at a time: unique names
                    done.append({"site": site, "camera": cam, "name": rec["name"], "description": rec["description"]})
            return web.json_response({**plan, "cameras": done, "cost": round(cost, 6),
                                      "stopped": stopped[0] if stopped else ""})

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
            box = req.query.get("view") == "box"         # the recorded pixels, for the side-by-side view
            return web.Response(body=res[2] if box else res[0], content_type="image/jpeg",
                                headers={"Cache-Control": "private, max-age=86400",
                                         "X-Zoom-Method": "Recorded pixels" if box else res[1]})

        @r.get("/api/analytics")
        async def analytics(req):
            q = req.query
            try:
                days = min(31.0, max(0.25, float(q.get("days", 7))))
            except ValueError:
                days = 7.0
            bucket = "day" if q.get("bucket") == "day" else "hour"
            site, us = q.get("site", ""), self.user_sites(req)
            if us is not None and not site:
                if len(us) != 1:
                    raise web.HTTPBadRequest(text="choose one of your sites")
                site = next(iter(us))
            a_ = self.analytics(site, q.get("camera", ""), days, bucket)
            if us is not None:
                a_["sites"] = [x for x in a_["sites"] if x in us]
            return web.json_response(a_)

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
            tags = body.get("tags", (self.reviews.get(eid) or {}).get("tags", []))
            if not isinstance(tags, list):
                raise web.HTTPBadRequest(text="tags must be a list")
            tags = list(dict.fromkeys(" ".join(str(x).split()) for x in tags if TAG.fullmatch(" ".join(str(x).split()))))[:12]
            if not mark and not body.get("note") and not tags:
                self.reviews.pop(eid, None)
                try:
                    await self.kv.delete(key)
                except Exception:  # noqa: BLE001
                    pass
                return web.json_response({})
            doc = {"mark": mark, "note": str(body.get("note", ""))[:500], "tags": tags,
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

        # -- plain-English rules and MCP ----------------------------------------------------------------
        def tool_ctx(req) -> dict:
            us = self.user_sites(req)
            cams = [{"site": c["site"], "camera": c["camera"], "name": names.label(self.names, c["site"], c["camera"])}
                    for c in self.cameras() if us is None or c["site"] in us]
            subs = [{"site": s["site"], "name": s["name"], "kind": s["kind"], "description": s.get("description", "")}
                    for s in self.subjects.values() if us is None or s["site"] in us]
            return {"cameras": cams, "subjects": subs}

        async def rules_now() -> tuple[list[dict], int]:
            try:
                if self.vkv is None:
                    raise LookupError
                e = await self.vkv.get("rules")
                return json.loads(e.value), e.revision
            except Exception:  # noqa: BLE001
                try:
                    return json.loads(dump_rules(parse_rules(json.dumps(self.cfg.config_rules)))), 0
                except (ValueError, TypeError):
                    return [], 0

        async def rules_save(rules: list[dict], rev: int) -> int:
            await verify_kv()
            try:
                return await self.vkv.update("rules", dump_rules(parse_rules(json.dumps(rules))), last=rev)
            except Exception:  # noqa: BLE001  changed meanwhile, or not created yet
                if rev == 0:
                    try:
                        return await self.vkv.create("rules", dump_rules(parse_rules(json.dumps(rules))))
                    except Exception:  # noqa: BLE001
                        pass
                raise LookupError("rules changed") from None

        @r.post("/api/rules/draft")
        async def draft_rules(req):
            key = os.environ.get("OPENROUTER_API_KEY", "")
            if not key:
                raise web.HTTPServiceUnavailable(text="plain-English rules need an OpenRouter key on this console "
                                                      "(OPENROUTER_API_KEY)")
            body = await req.json()
            text = " ".join(str(body.get("text", "")).split())
            if not text:
                raise web.HTTPBadRequest(text="say what you want to be alerted about")
            current = body.get("rules")
            if not isinstance(current, list):
                current = (await rules_now())[0]
            try:
                current = json.loads(dump_rules(parse_rules(json.dumps(current))))
                res = await asyncio.get_running_loop().run_in_executor(
                    None, lambda: ruletools.draft(key, self.cfg.assist_model, text, current, tool_ctx(req)))
            except (ValueError, TypeError) as ex:
                raise web.HTTPBadRequest(text=str(ex)) from None
            except Exception as ex:  # noqa: BLE001  network
                raise web.HTTPBadGateway(text=f"the model couldn't be asked: {type(ex).__name__}") from None
            log.info("rules draft (%s, $%.4f): %r -> %s", self.cfg.assist_model, res["cost"], text[:120],
                     "; ".join(res["changes"]) or "no change")
            return web.json_response(res)

        @r.post("/api/mcp")
        async def mcp(req):
            try:
                body = await req.json()
            except ValueError:
                return web.json_response({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            batch = body if isinstance(body, list) else [body]
            out = [x for x in [await ruletools.mcp(b, rules_now, rules_save, tool_ctx(req)) for b in batch
                               if isinstance(b, dict)] if x is not None]
            if not out:
                return web.Response(status=202)
            return web.json_response(out if isinstance(body, list) else out[0])

        # -- investigations: events whose clips are kept until deleted (investigations.py) ------------------------
        def invs():
            if self.inv is None:
                raise web.HTTPServiceUnavailable(text="investigations are unavailable: their store on the hub couldn't be opened")
            return self.inv

        def by(req) -> str:
            """Who did it: the signed-in person, else the console's role (no sign-in)."""
            ident = req.get("ident") or {}
            return (ident.get("user") or "")[:120] or self.role_of(req)

        def inv_visible(req, inv: dict) -> bool:
            """Every site in it is shown here and, for someone limited to some sites, is one of theirs."""
            sites, us = inv.get("sites") or [], self.user_sites(req)
            if not all(self.site_ok(s_) for s_ in sites):
                return False
            return us is None or (bool(sites) and set(sites) <= us)

        def inv_of(req) -> dict:
            iid = req.match_info["iid"]
            inv = invs().invs.get(iid) if invlib.ID.fullmatch(iid) else None
            if inv is None or not inv_visible(req, inv):
                raise web.HTTPNotFound(text="no such investigation")
            return inv

        def item_of(req, inv: dict) -> dict:
            it = invs().items.get(inv["id"], {}).get(req.match_info["item"])
            if it is None:
                raise web.HTTPNotFound(text="that event isn't in this investigation")
            return it

        async def body_json(req) -> dict:
            try:
                b = await req.json()
            except ValueError:
                raise web.HTTPBadRequest(text="send JSON") from None
            if not isinstance(b, dict):
                raise web.HTTPBadRequest(text="send a JSON object")
            return b

        @r.get("/api/investigations")
        async def list_investigations(req):
            eid = req.query.get("event", "")
            out = []
            for inv in sorted(invs().invs.values(), key=lambda i: i.get("updated_at") or "", reverse=True):
                if inv_visible(req, inv):
                    s_ = invs().summary(inv)
                    if eid:
                        s_["has_event"] = eid in invs().items.get(inv["id"], {})
                    out.append(s_)
            return web.json_response({"investigations": out})

        @r.post("/api/investigations")
        async def create_investigation(req):
            b, us = await body_json(req), self.user_sites(req)
            site = str(b.get("site") or "")
            if us is not None and not site:
                if len(us) != 1:
                    raise web.HTTPBadRequest(text="choose one of your sites for the investigation")
                site = next(iter(us))
            if site and (not self.site_ok(site) or (us is not None and site not in us)):
                raise web.HTTPNotFound(text="no such site here")
            if not str(b.get("title") or "").strip():
                raise web.HTTPBadRequest(text="give the investigation a title")
            inv = await invs().create(b.get("title"), b.get("notes", ""), by(req), [site] if site else [])
            log.info("investigation %s opened by %s", inv["id"], inv["created_by"])
            return web.json_response(invs().full(inv), status=201)

        @r.get("/api/investigations/{iid}")
        async def get_investigation(req):
            return web.json_response(invs().full(inv_of(req)))

        @r.patch("/api/investigations/{iid}")
        async def patch_investigation(req):
            inv, b = inv_of(req), await body_json(req)
            try:
                inv = await invs().update(inv["id"], {k: b[k] for k in ("title", "notes", "status") if k in b}, by(req))
            except ValueError as ex:
                raise web.HTTPBadRequest(text=str(ex)) from None
            return web.json_response(invs().full(inv))

        @r.delete("/api/investigations/{iid}")
        async def delete_investigation(req):
            inv = inv_of(req)
            n = await invs().delete(inv["id"])
            log.warning("investigation %s (%r) deleted by %s with %d item(s)", inv["id"], inv["title"], by(req), n)
            return web.json_response({"deleted": inv["id"], "items": n})

        @r.post("/api/investigations/{iid}/items")
        async def add_item(req):
            """Copy an event (and its clip and snapshot) into the investigation. A clip the edge box no longer has
            doesn't stop it: the item is kept with the snapshot and the event, and says the clip was missing."""
            inv, b = inv_of(req), await body_json(req)
            eid = str(b.get("event_id") or "")
            if not invlib.EVENT_ID.fullmatch(eid):
                raise web.HTTPBadRequest(text="bad event id")
            ev = self.index.events.get(eid)
            us = self.user_sites(req)
            if ev is None or not self.site_ok(ev.get("site", "")) or (us is not None and ev.get("site") not in us):
                raise web.HTTPNotFound(text="unknown event (or no longer kept here)")
            if inv["status"] != "open":
                raise web.HTTPConflict(text="this investigation is closed: reopen it to add events")
            if us is not None and not set(inv.get("sites") or []) | {ev.get("site")} <= us:
                raise web.HTTPNotFound(text="no such site here")
            old = invs().items.get(inv["id"], {}).get(eid)
            if old is not None:
                return web.json_response({**old, "already": True})

            async def snapshot():
                return await self.snapshot(eid)

            async def clip():
                try:   # the progressive MP4, through the clip cache (clipstore.py)
                    meta = await self.clip_meta(eid)
                    path = await self.clip_file(eid, "")
                    data = await asyncio.to_thread(lambda: open(path, "rb").read())
                except web.HTTPException as ex:
                    raise LookupError(ex.text or ex.reason) from None
                except Exception as ex:  # noqa: BLE001  NATS trouble
                    raise LookupError(f"the clip couldn't be fetched ({type(ex).__name__})") from None
                return data, meta

            try:
                it = await invs().attach(inv["id"], dict(ev), self.reviews.get(eid), by=by(req), note=b.get("note", ""),
                                         camera_name=names.label(self.names, ev.get("site", ""), ev.get("camera", "")),
                                         snapshot=snapshot, clip=clip)
            except invlib.StorageFull:
                raise web.HTTPInsufficientStorage(text="investigation storage is full: nothing was dropped to make room. "
                                                       "Export and delete an old investigation, or raise its limit") from None
            except KeyError:
                raise web.HTTPNotFound(text="the investigation was deleted meanwhile") from None
            log.info("investigation %s: %s added by %s (clip %s)", inv["id"], eid, it["added_by"],
                     "missing" if it["clip_missing"] else f"{it['clip']['size']} bytes")
            return web.json_response(it, status=201)

        @r.patch("/api/investigations/{iid}/items/{item}")
        async def patch_item(req):
            inv = inv_of(req)
            it, b = item_of(req, inv), await body_json(req)
            return web.json_response(await invs().update_item(inv["id"], it["event_id"], b.get("note", "")))

        @r.delete("/api/investigations/{iid}/items/{item}")
        async def delete_item(req):
            inv = inv_of(req)
            it = item_of(req, inv)
            await invs().remove_item(inv["id"], it["event_id"])
            log.warning("investigation %s: %s removed by %s", inv["id"], it["event_id"], by(req))
            return web.json_response({"removed": it["event_id"]})

        async def send_blob(req, ref: dict, content_type: str, extra: dict | None = None):
            """A stored blob, a chunk at a time, with HTTP range requests (Safari needs them to play a video)."""
            n = ref.get("size") or 0
            hdr = {"Cache-Control": "private, max-age=86400", "Accept-Ranges": "bytes", **(extra or {})}
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", req.headers.get("Range", "").strip())
            a, b_, status = 0, n - 1, 200
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    a, b_ = int(m.group(1)), int(m.group(2)) if m.group(2) else n - 1
                else:
                    a, b_ = max(0, n - int(m.group(2))), n - 1
                b_ = min(b_, n - 1)
                if a > b_ or a >= n:
                    return web.Response(status=416, headers={**hdr, "Content-Range": f"bytes */{n}"})
                status = 206
                hdr["Content-Range"] = f"bytes {a}-{b_}/{n}"
            resp = web.StreamResponse(status=status, headers=hdr)
            resp.content_type = content_type
            resp.content_length = b_ - a + 1 if n else 0
            await resp.prepare(req)
            if req.method != "HEAD" and n:
                async for chunk in invs().store.read_blob(ref["object"], a, b_ + 1):
                    await resp.write(chunk)
            await resp.write_eof()
            return resp

        @r.get("/api/investigations/{iid}/items/{item}/clip")
        async def item_clip(req):
            it = item_of(req, inv_of(req))
            if not it.get("clip"):
                raise web.HTTPNotFound(text="no clip was kept for this event: " + (it.get("clip_note") or "it was missing"))
            c = it["clip"]
            return await send_blob(req, c, "video/mp4", {"X-Clip-Start": str(c.get("start", "")),
                                                         "X-Clip-Source": str(c.get("source", "")),
                                                         "X-Content-SHA256": c.get("sha256", "")})

        @r.get("/api/investigations/{iid}/items/{item}/snapshot")
        async def item_snapshot(req):
            it = item_of(req, inv_of(req))
            if not it.get("snapshot"):
                raise web.HTTPNotFound(text="no snapshot was kept for this event")
            try:
                w = int(req.query.get("w", 0))
            except ValueError:
                w = 0
            if not w:
                return await send_blob(req, it["snapshot"], "image/jpeg")
            jpeg = b"".join([c async for c in invs().store.read_blob(it["snapshot"]["object"])])
            jpeg = await asyncio.get_running_loop().run_in_executor(None, thumbnail, jpeg, max(120, min(w, 960)))
            return web.Response(body=jpeg, content_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})

        @r.get("/api/investigations/{iid}/export")
        async def export_investigation(req):
            """A zip of the clips, snapshots and a manifest (JSON and HTML, with SHA-256s), streamed as it's made."""
            inv = inv_of(req)
            name = f"investigation-{inv['id']}-{re.sub(r'[^A-Za-z0-9]+', '-', inv['title']).strip('-')[:40] or 'export'}.zip"
            resp = web.StreamResponse(headers={"Content-Disposition": f'attachment; filename="{name}"',
                                               "Cache-Control": "no-store"})
            resp.content_type = "application/zip"
            await resp.prepare(req)
            await invs().export(inv["id"], resp.write, by=by(req), tz=self.cfg.tz)
            await resp.write_eof()
            log.info("investigation %s exported by %s", inv["id"], by(req))
            return resp

        # -- known subjects --------------------------------------------------------------------------------
        def subj(req) -> tuple[str, dict]:
            k = f"{req.match_info['site']}.{req.match_info['slug']}"
            if k not in self.subjects or not self.site_ok(req.match_info["site"]):
                raise web.HTTPNotFound(text="no such subject")
            return k, self.subjects[k]

        @r.get("/api/subjects")
        async def list_subjects(req):
            us, site = self.user_sites(req), req.query.get("site", "")
            return web.json_response({"subjects": [
                {**subjectlib.public(s), "slug": subjectlib.slug(s["name"])} for s in sorted(
                    self.subjects.values(), key=lambda s: (s["site"], s["name"].lower()))
                if (us is None or s["site"] in us) and self.site_ok(s["site"]) and (not site or s["site"] == site)],
                "kinds": list(subjectlib.KINDS)})

        @r.get("/api/subjects/{site}/{slug}/ref/{n}")
        async def subject_ref(req):
            _, s = subj(req)
            try:
                ref = s["refs"][int(req.match_info["n"])]
            except (ValueError, IndexError):
                raise web.HTTPNotFound(text="no such picture") from None
            import base64
            return web.Response(body=base64.b64decode(ref["jpeg_b64"]), content_type="image/jpeg",
                                headers={"Cache-Control": "private, max-age=3600"})

        @r.put("/api/subjects/{site}/{slug}")
        async def put_subject(req):
            k, s = subj(req)
            body = await req.json()
            try:
                new = subjectlib.clean({**s, **{x: body[x] for x in ("kind", "description", "ignore") if x in body}})
            except ValueError as ex:
                raise web.HTTPBadRequest(text=str(ex)) from None
            await self.subjects_kv.put(k, json.dumps(new).encode())
            self.subjects[k] = new
            return web.json_response(subjectlib.public(new))

        @r.delete("/api/subjects/{site}/{slug}")
        async def del_subject(req):
            k, s = subj(req)
            n = req.query.get("ref")
            if n is not None:      # forget one picture
                try:
                    s["refs"].pop(int(n))
                except (ValueError, IndexError):
                    raise web.HTTPNotFound(text="no such picture") from None
                await self.subjects_kv.put(k, json.dumps(s).encode())
                return web.json_response(subjectlib.public(s))
            try:
                await self.subjects_kv.delete(k)
            except Exception:  # noqa: BLE001
                pass
            self.subjects.pop(k, None)
            log.info("subject %s deleted", k)
            return web.json_response({})

        @r.post("/api/events/{eid}/subject")
        async def tag_subject(req):
            """'This is Bella': keep the box's crop as a reference picture of a (new or known) subject. ``bbox`` (fractions
            of the frame) is a box the owner drew on the snapshot; without it, the detector's box. ``crop_b64`` + ``frame_s``
            instead: the owner's box cut from a paused frame of the clip (the still often isn't the best view); the
            console cuts it at the clip's full resolution. ``ignore``: never alert for this subject (left as it was
            when not given)."""
            eid = req.match_info["eid"]
            e = self.index.events.get(eid)
            if e is None:
                raise web.HTTPNotFound(text="unknown event")
            body = await req.json()
            bbox, drawn = (e.get("claim") or {}).get("bbox"), body.get("bbox") is not None
            if drawn:
                try:
                    bbox = subjectlib.clean_bbox(body["bbox"])
                except ValueError as ex:
                    raise web.HTTPBadRequest(text=str(ex)) from None
            fam = FAMILY.get((e.get("claim") or {}).get("label", ""), (e.get("verdict") or {}).get("label") or "person")
            k = subjectlib.key(e["site"], str(body.get("name", "")))
            old = self.subjects.get(k, {})
            try:
                doc = subjectlib.clean({**old, "site": e["site"], "name": body.get("name", ""),
                                        "kind": body.get("kind") or old.get("kind") or fam,
                                        "description": body.get("description", old.get("description", "")),
                                        "ignore": body["ignore"] if "ignore" in body else old.get("ignore", False)})
            except ValueError as ex:
                raise web.HTTPBadRequest(text=str(ex)) from None
            frame_s = None
            if body.get("crop_b64") is not None:      # a box drawn on a frame of the clip
                import base64
                import binascii
                try:
                    raw = base64.b64decode(str(body["crop_b64"]), validate=True)
                    frame_s = round(min(3600.0, max(0.0, float(body.get("frame_s") or 0))), 3)
                    if len(raw) > 600_000:
                        raise ValueError("the frame crop is too big")
                    crop = await asyncio.get_running_loop().run_in_executor(None, subjectlib.frame_crop, raw)
                except (binascii.Error, TypeError) as ex:
                    raise web.HTTPBadRequest(text="crop_b64 isn't base64") from ex
                except ValueError as ex:
                    raise web.HTTPBadRequest(text=str(ex)) from None
            else:
                jpeg = await self.snapshot(eid)
                if jpeg is None or not bbox:
                    raise web.HTTPNotFound(text="this event's snapshot is no longer kept")
                crop = await asyncio.get_running_loop().run_in_executor(
                    None, lambda: subjectlib.ref_crop(jpeg, bbox, margin=0.04 if drawn else 0.15))
            doc = subjectlib.add_ref(doc, eid, crop, frame_s)
            await self.subjects_kv.put(k, json.dumps(doc).encode())
            self.subjects[k] = doc
            rv = dict(self.reviews.get(eid) or {"mark": "", "note": ""})
            rv["tags"] = list(dict.fromkeys([*rv.get("tags", []), doc["name"]]))[:12]
            rv["at"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
            await self.kv.put(eid, json.dumps(rv).encode())
            self.reviews[eid] = rv
            log.info("event %s tagged as subject %s (%d picture(s))", eid, k, len(doc["refs"]))
            return web.json_response({"subject": {**subjectlib.public(doc), "slug": subjectlib.slug(doc["name"])},
                                      "review": rv})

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
            return {"id": k, **{x: d.get(x) for x in ("platform", "name", "added", "last_seen", "prefs")}}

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
            prefs = body["prefs"] if "prefs" in body else old.get("prefs")   # re-registering keeps the settings
            if prefs is not None:
                try:
                    d["prefs"] = fcm.parse_prefs(prefs)
                except ValueError as ex:
                    raise web.HTTPBadRequest(text=str(ex)) from None
            await self.push_kv.put(k, json.dumps(d).encode())
            log.info("device registered: %s %s", d["platform"], d["name"] or k[:8])
            return web.json_response(public(k, d))

        @r.get("/api/devices/{key}")
        async def get_device(req):
            """One device and its notification settings (the app asks with sha1 of its own token)."""
            k = req.match_info["key"]
            d = (await devices()).get(k) if re.fullmatch(r"[0-9a-f]{40}", k) else None
            if d is None:
                raise web.HTTPNotFound(text="this device isn't registered here")
            return web.json_response(public(k, d))

        @r.put("/api/devices/{key}/prefs")
        async def put_prefs(req):
            """What this device wants to be notified about (fcm.parse_prefs); null clears it (every alert)."""
            k = req.match_info["key"]
            d = (await devices()).get(k) if re.fullmatch(r"[0-9a-f]{40}", k) else None
            if d is None:
                raise web.HTTPNotFound(text="this device isn't registered here")
            body = await req.json() if req.can_read_body else None
            try:
                prefs = None if body is None else fcm.parse_prefs(body)
            except ValueError as ex:
                raise web.HTTPBadRequest(text=str(ex)) from None
            if prefs is None:
                d.pop("prefs", None)
            else:
                d["prefs"] = prefs
            await self.push_kv.put(k, json.dumps(d).encode())
            log.info("device %s: notification settings %s", d.get("name") or k[:8], "cleared" if prefs is None else "saved")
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

        def who(req) -> str:
            return ((req.get("ident") or {}).get("user") or "")[:120]

        @r.get("/api/admin/sites")
        async def admin_sites(_):
            return web.json_response(await self.admin_sites())

        @r.post("/api/admin/sites/preview")
        async def admin_preview(req):
            try:
                sr = sitelib.SiteRequest.parse(await req.json())
            except (ValueError, TypeError, AttributeError) as ex:
                raise web.HTTPBadRequest(text=str(ex)) from None
            return web.json_response(sitelib.generate(sr))

        @r.post("/api/admin/sites")
        async def admin_add(req):
            try:
                sr = sitelib.SiteRequest.parse(await req.json())
            except (ValueError, TypeError, AttributeError) as ex:
                raise web.HTTPBadRequest(text=str(ex)) from None
            if sr.name in self.cfg.sites or sr.name in self.kv_sites:
                raise web.HTTPConflict(text=f"site {sr.name} is already on the list")
            if sr.mode == "leaf" and any(r_.get("domain") == sr.domain for r_ in self.kv_sites.values()):
                raise web.HTTPConflict(text=f"JetStream domain {sr.domain} is already used by another site")
            try:
                res = await self.add_site(sr, who(req))
            except (LookupError, asyncio.TimeoutError, nats.errors.Error) as ex:
                raise web.HTTPBadGateway(text=f"the hub's NATS refused: {ex or type(ex).__name__}") from None
            return web.json_response({**res, **sitelib.generate(sr)})

        @r.delete("/api/admin/sites/{name}")
        async def admin_remove(req):
            name = req.match_info["name"]
            if not NAME.fullmatch(name):
                raise web.HTTPBadRequest(text="bad site name")
            if name in self.cfg.sites and name not in self.kv_sites:
                raise web.HTTPConflict(text=f"{name} is in the config file's sites list: remove it there")
            try:
                res = await self.remove_site(name, source=req.query.get("source", "1") != "0")
            except LookupError:
                raise web.HTTPNotFound(text=f"{name} wasn't added here") from None
            except (asyncio.TimeoutError, nats.errors.Error) as ex:
                raise web.HTTPBadGateway(text=f"the hub's NATS refused: {ex or type(ex).__name__}") from None
            return web.json_response(res)

        @r.get("/api/admin/labels/{site}")
        async def admin_labels(req):
            site = req.match_info["site"]
            if not NAME.fullmatch(site) or not self.site_ok(site):
                raise web.HTTPNotFound(text="no such site here")
            hbs = [d for (s_, _), d in self.edge_status.items() if s_ == site]
            try:
                entries, revs = await labelsets.load(await self.labels_kv(site), site)
                reach = None
            except Exception as ex:  # noqa: BLE001  leaf down: show what the edge last reported
                entries, revs, reach = {}, {}, f"the site's labels can't be read now ({type(ex).__name__}): is its leaf link up?"
            return web.json_response({**labelsets.view(site, entries, revs, hbs), "domain": self.site_domain(site),
                                      "unreachable": reach})

        async def put_labels(req, site: str, camera: str = ""):
            if not NAME.fullmatch(site) or (camera and not NAME.fullmatch(camera)) or not self.site_ok(site):
                raise web.HTTPNotFound(text="no such site or camera here")
            body = await req.json()
            try:
                e = labelsets.entry(body, who(req))
            except ValueError as ex:
                raise web.HTTPBadRequest(text=str(ex)) from None
            k, rev = labelsets.key(site, camera), int(body.get("revision") or 0)
            try:
                kv = await self.labels_kv(site)
            except Exception as ex:  # noqa: BLE001
                raise web.HTTPBadGateway(text=f"can't reach the site's NATS ({type(ex).__name__}): is its leaf link up? "
                                              "Nothing was saved.") from None
            try:
                if e is None:
                    if rev:
                        await kv.delete(k, last=rev)
                    new = 0
                elif rev:
                    new = await kv.update(k, json.dumps(e).encode(), last=rev)
                else:
                    new = await kv.create(k, json.dumps(e).encode())
            except (asyncio.TimeoutError, nats.errors.TimeoutError, nats.errors.NoRespondersError) as ex:
                raise web.HTTPBadGateway(text=f"the site's NATS didn't answer ({type(ex).__name__}); nothing was saved") from None
            except Exception:  # noqa: BLE001  wrong last revision, or created meanwhile
                raise web.HTTPConflict(text="someone changed these labels since you loaded them; reload and try again") from None
            log.info("labels %s: %s by %s", k, ",".join(e["labels"]) if e else "inherit", who(req) or "the owner")
            return web.json_response({"key": k, "entry": e, "revision": new})

        @r.put("/api/admin/labels/{site}")
        async def put_site_labels(req):
            return await put_labels(req, req.match_info["site"])

        @r.put("/api/admin/labels/{site}/{camera}")
        async def put_camera_labels(req):
            return await put_labels(req, req.match_info["site"], req.match_info["camera"])

        @r.get("/api/storage")
        async def storage(req):
            # a viewer (public demo) can't make the console re-check every server on demand
            if (req.query.get("refresh") and self.cfg.role != "viewer") or not self.storage["checked"]:
                await self.check_storage()
            return web.json_response({**self.storage, "warn_pct": self.cfg.warn_pct})

        @r.get("/api/health")
        async def health(req):
            h, us = await self.health(), self.user_sites(req)
            if us is not None:
                h["cameras"] = [c for c in h["cameras"] if c["site"] in us]
                h["agents"] = [x for x in h["agents"] if next((e.site for e in self.cfg.edges if e.name == x["edge"]), "") in us]
                h["leafs"] = None
            return web.json_response(h)

        @r.get("/api/health/history")
        async def health_history(req):
            """Each edge's heartbeats over the last ``hours`` (max 24) as chart columns (healthhist.FIELDS)."""
            try:
                hours = min(24.0, max(0.25, float(req.query.get("hours") or 6)))
            except ValueError:
                raise web.HTTPBadRequest(text="hours must be a number") from None
            us, since = self.user_sites(req), time.time() - hours * 3600
            edges = []
            for k in self.hist.keys():
                site, _, edge = k.partition(".")
                if (us is not None and site not in us) or not self.site_ok(site):
                    continue
                s = self.hist.series(k, since)
                if s["t"]:
                    edges.append({"key": k, "site": site, "edge": edge, "series": s})
            return web.json_response({"hours": hours, "now": time.time(), "edges": edges},
                                     headers={"Cache-Control": "no-store"})

        # Event search (search.py): a cvkit+ cloud feature, on nas01 for now. Off (404) without CVKIT_SEARCH_URL.
        searchlib.add_routes(r, self, searchlib.from_env())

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
            if req.path.startswith("/auth/"):      # sign-in pages: anyone may sign in or out
                return await handler(req)
            read = req.method in ("GET", "HEAD", "OPTIONS")
            role_ = self.role_of(req)
            if req.path.startswith("/api/admin") and (role_ != "owner" or self.user_sites(req) is not None):
                raise web.HTTPForbidden(text="the Admin tab is for owners of every site")
            if role_ == "viewer":
                if not read:
                    raise web.HTTPForbidden(text="this console is read-only")
                if VIEWER_DENIED_READS.match(req.path) or (VIEWER_ZOOM_READS.match(req.path) and not self.cfg.viewer_zoom):
                    raise web.HTTPForbidden(text="not available on this read-only console")
            elif (role_ != "owner" and not read
                    and not (req.method == "POST" and REVIEWER_WRITES.match(req.path))
                    and not (req.method in ("POST", "PATCH") and INVESTIGATION_WRITES.match(req.path))):
                raise web.HTTPForbidden(text="this console is review-only: you can mark events, not change settings")
            return await handler(req)

        a = self.cfg.auth
        base_origin = "{0.scheme}://{0.netloc}".format(urllib.parse.urlsplit(a.base_url))

        @web.middleware
        async def signed_in(req, handler):
            """With sign-in on, every page and API call needs a session: pages go to the sign-in page, API calls get
            401. Writes must come from the console's own pages (Origin), on top of the SameSite=Lax cookie."""
            req["ident"] = self.identity(req)
            if a.mode != "oidc" or req.path.startswith("/auth/") or req.path == "/healthz":
                return await handler(req)
            if req["ident"] is None:
                if req.path.startswith("/api/"):
                    raise web.HTTPUnauthorized(text="sign in first", headers={"WWW-Authenticate": 'Bearer realm="cvkit"'})
                nxt = auth_.safe_next(req.path_qs)
                raise web.HTTPFound(f"{a.base_url}auth/login" + (f"?next={urllib.parse.quote(nxt)}" if nxt else ""))
            origin = req.headers.get("Origin")
            if req.method not in ("GET", "HEAD", "OPTIONS") and origin and origin != base_origin:
                raise web.HTTPForbidden(text="cross-site request refused")
            return await handler(req)

        if a.mode == "oidc":
            oidc = auth_.OIDC(a)
            self.oidc = oidc

            def cookie(resp, name, value, max_age):
                resp.set_cookie(name, value, max_age=max_age, path=a.path, secure=a.secure, httponly=True, samesite="Lax")

            @r.get("/auth/login")
            async def login(req):
                return web.Response(text=auth_.signin_page(a.providers, req.query.get("next", "")),
                                    content_type="text/html", headers=auth_.PAGE_HEADERS)

            @r.get("/auth/start/{provider}")
            async def start(req):
                p = req.match_info["provider"]
                if p not in a.providers:
                    raise web.HTTPNotFound(text="no such sign-in provider here")
                oidc.http = self.http
                try:
                    url, st = await oidc.start(p, req.query.get("next", ""))
                except Exception as ex:  # noqa: BLE001  provider unreachable
                    log.warning("sign-in with %s: discovery failed: %s", p, type(ex).__name__)
                    return web.Response(text=auth_.signin_page(a.providers, error=f"Couldn't reach {p.title()}; try again."),
                                        content_type="text/html", status=502, headers=auth_.PAGE_HEADERS)
                resp = web.HTTPFound(url)
                cookie(resp, auth_.STATE_COOKIE, st, 600)
                raise resp

            @r.get("/auth/callback/{provider}")
            async def callback(req):
                p = req.match_info["provider"]
                if p not in a.providers:
                    raise web.HTTPNotFound(text="no such sign-in provider here")
                oidc.http = self.http
                try:
                    claims, nxt = await oidc.finish(p, dict(req.query), req.cookies.get(auth_.STATE_COOKIE, ""))
                    email = oidc.email(p, claims)
                except auth_.SignInError as ex:
                    log.info("sign-in with %s refused: %s", p, ex)
                    resp = web.Response(text=auth_.signin_page(a.providers, error=str(ex)), content_type="text/html",
                                        status=400, headers=auth_.PAGE_HEADERS)
                    resp.del_cookie(auth_.STATE_COOKIE, path=a.path)
                    return resp
                except Exception as ex:  # noqa: BLE001  provider unreachable
                    log.warning("sign-in with %s failed: %s", p, type(ex).__name__)
                    return web.Response(text=auth_.signin_page(a.providers, error=f"Couldn't reach {p.title()}; try again."),
                                        content_type="text/html", status=502, headers=auth_.PAGE_HEADERS)
                user = a.user(email)
                if user is None:
                    log.info("sign-in by %s (%s): not on [auth.users]", email, p)
                    resp = web.Response(text=auth_.refused_page(email), content_type="text/html", status=403,
                                        headers=auth_.PAGE_HEADERS)
                    resp.del_cookie(auth_.STATE_COOKIE, path=a.path)
                    return resp
                log.info("signed in: %s (%s) as %s", email, p, user.role)
                ttl = int(a.session_hours * 3600)
                resp = web.HTTPSeeOther(a.base_url + nxt)
                cookie(resp, auth_.SESSION_COOKIE, auth_.sign({"e": email, "n": str(claims.get("name", ""))[:80], "p": p,
                                                               "exp": time.time() + ttl}, a.session_secret, "session"), ttl)
                resp.del_cookie(auth_.STATE_COOKIE, path=a.path)
                raise resp

            async def logout(_):
                resp = web.HTTPSeeOther(f"{a.base_url}auth/login")
                resp.del_cookie(auth_.SESSION_COOKIE, path=a.path)
                raise resp
            r.post("/auth/logout")(logout)
            r.get("/auth/logout")(logout)

        @web.middleware
        async def own_sites(req, handler):
            """A person limited to some sites ([auth.users] sites) can't name another site's camera or event."""
            us = self.user_sites(req)
            if us is not None and req.path.startswith("/api/"):
                site = req.match_info.get("site") or req.query.get("site", "")
                eid = req.match_info.get("eid")
                if eid is not None:
                    site = (self.index.events.get(eid) or {}).get("site", site or "?")
                if site and site not in us:
                    raise web.HTTPNotFound(text="no such site here")
                if req.path.startswith(("/api/storage", "/api/rules", "/api/cloud", "/api/devices", "/api/mcp")) and req.method != "GET":
                    raise web.HTTPForbidden(text="settings for every site are for owners of every site")
            return await handler(req)

        app = web.Application(client_max_size=1 << 20, middlewares=[signed_in, role, own_sites, compress])
        app.add_routes(r)
        return app

    async def run(self) -> None:
        self.http = aiohttp.ClientSession()
        await self.connect()
        asyncio.create_task(self.storage_loop())
        asyncio.create_task(self.seen_loop())
        asyncio.create_task(self.hist_loop())
        asyncio.create_task(self.sites_loop())
        if self.cfg.auto_describe:
            self.describe_queue = asyncio.Queue()
            asyncio.create_task(self.describe_loop())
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
