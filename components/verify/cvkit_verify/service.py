"""cvkit-verify: Tier 2. Check Tier 1 detections with a vision model, merge cameras that see the same thing,
publish verified events and raise alerts.

    hub DETECT stream (sourced from every edge box)
      events.detect.<site>.<cam>  kind=start  ─┐
      snapshots.<site>.<cam>.<id>              ├─> window (batch_window_s) ─> dedupe per camera group
                                               │      ─> one vision call per group ─> verdict
                                               └─> events.verified.<site>.<cam>   (every original event)
                                                   alerts.<site>.<cam>            (rules, cooldown) + push sinks

Cost scales with activity, not cameras: only start events are checked, overlapping cameras (config
``groups``) share one call per window, and a daily budget caps spend. Over budget or with the API down,
events are published as unverified and rules with ``unverified = true`` still alert, so a person is never
silently dropped.

Cloud on/off: KV ``cvkit_verify.cloud`` holds {"enabled": bool, "sample_pct": 0..100}, set from cvkit-console.
With the cloud off, the Hailo's detections decide alone (status ``hailo``): rules alert on the Tier 1 label and
score, and nothing is spent, except that ``sample_pct`` of them are still sent to the model *after* the alert
decision, purely to measure how often the Hailo is right (the verdict is stored as ``shadow`` on the event and
changes nothing). The console's Analytics compares the two modes.

Replay (``[vision_cache]``, replay.py): for looped footage such as the public demo, record each verdict once, then
answer from the recording and never call the model. Replayed verdicts say so on the event (``replayed``).

The model comes from NATS KV ``cvkit_verify.model`` (written by the monthly benchmark's best-value pick),
else ``model`` in the config. The OpenRouter key is OPENROUTER_API_KEY.

  cvkit-verify -c /etc/cvkit-verify/config.toml
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import logging
import os
import random
import signal
import time
import tomllib
from collections import defaultdict
from dataclasses import dataclass, field

import nats
import requests
from nats.js.api import ConsumerConfig, DeliverPolicy, DiscardPolicy, StorageType, StreamConfig
from nats.js.errors import KeyDeletedError, KeyNotFoundError

import base64
import uuid

from . import fcm, names, replay, subjects as subjectlib, vision
from .alerts import Alerter, Rule, dump_rules, parse_rules, summarise

log = logging.getLogger("cvkit_verify")
# Connection-level failures where the request most likely never reached the model.
STALE_CONN = ("ConnectionError", "SSLError", "ChunkedEncodingError")
# OpenRouter answers 402 when the key's credit or limit is used up. The fallback model uses the same key, so
# trying it is pointless: run Hailo-only (as with the cloud off) and try the cloud again after CREDIT_RETRY_S.
NO_CREDIT = "HTTP 402"
CREDIT_RETRY_S = 900.0


@dataclass
class Config:
    nats_url: str = "nats://nats.cvkit:4222"
    source_stream: str = "DETECT"
    subject: str = "events.detect.>"
    durable: str = "verify"
    out_stream: str = "VERIFIED"
    out_max_age_s: float = 30 * 86400   # how long VERIFIED keeps verdicts and alerts (the public demo: an hour)
    kv_bucket: str = "cvkit_verify"
    model: str = "anthropic/claude-haiku-5.5"
    fallback: str = ""
    batch_window_s: float = 4.0     # collect this long, then dedupe and verify
    max_checks_per_group: int = 3   # calls per camera group and window (one-box: per group and label family)
    # Ask about every box of a window in one call (numbered boxes on the frame, a sheet of crops), so each event
    # gets its own verdict. Off: the one-box path (one call on the highest-scoring box, its verdict copied).
    multi_box: bool = True
    max_boxes: int = vision.MAX_BOXES   # per call; more boxes in a window take another call
    # The model for multi-box calls; "" = the one in use for one-box checks (KV ``model``, else ``model``). Kept apart
    # because a multi-box answer is several times longer: a model that thinks at length is fine for one box and far
    # too slow for eight. ``multibox_reasoning``: "off", "low", "medium", "high" or "" (the model's default).
    multibox_model: str = ""
    multibox_reasoning: str = ""
    # Multi-box calls go only to providers that neither keep nor train on the frames (OpenRouter data_collection=deny).
    private_providers: bool = True
    max_usd_day: float = 2.0
    min_tier1_confidence: float = 0.0
    tz: str = "Australia/Hobart"
    status_interval_s: float = 60.0
    groups: dict[str, list[str]] = field(default_factory=dict)   # name -> cameras that overlap
    # Known subjects (KV cvkit_subjects): "always" sends a site's references with every cloud check of that family, so
    # events say who it was; "rules" only when a rule names subjects or wants unknown ones; "off" never.
    identify: str = "always"
    rules: list[Rule] = field(default_factory=list)
    # The config's [[alert]] rules replace KV ``rules`` at every start (a deployment whose rules live in its config,
    # such as the read-only public demo), instead of only seeding KV the first time.
    rules_from_config: bool = False
    # Push sinks (Telegram, webhook, ntfy, app push) for alerts; off: alerts go to NATS only, whatever the env says.
    push: bool = True
    vision_cache: replay.CacheConfig = field(default_factory=replay.CacheConfig)


def load(path: str) -> Config:
    d = tomllib.load(open(path, "rb")) if path and os.path.exists(path) else {}
    rules = [Rule.from_dict(r) for r in d.pop("alert", [])]
    cache = replay.CacheConfig.from_dict(d.pop("vision_cache", None))
    cfg = Config(**{k: v for k, v in d.items() if k in Config.__dataclass_fields__})
    cfg.rules = rules or [Rule()]
    cfg.vision_cache = cache
    return cfg


def verdict_of(v: vision.Verdict) -> dict:
    """The model's answer as it goes on events.verified.* and alerts."""
    return {"real": v.real, "label": v.label, "people": v.people, "others": v.others, "confidence": v.confidence,
            "description": v.description}


class Verifier:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.key = os.environ.get("OPENROUTER_API_KEY", "")
        self.model = cfg.model
        self.alerter = Alerter(cfg.rules, cfg.tz)
        self.cam_group = {c: g for g, cams in cfg.groups.items() for c in cams}
        self.pending: list[dict] = []
        self.session = requests.Session()
        self.day, self.spent = dt.date.today(), 0.0
        self.stats = defaultdict(int)
        self.budget_warned = False
        self.cloud = {"enabled": True, "sample_pct": 0.0}   # from KV ``cloud``; see the module doc
        self.no_credit_until = 0.0                          # monotonic; > now while the key is out of credit
        self.tasks: set[asyncio.Task] = set()
        self.alerter.fcm = fcm.FCM.from_env() if cfg.push else None
        self.names: dict[str, str] = {}
        self.cache = replay.VisionCache(cfg.vision_cache)
        if self.cache.mode == "replay":
            self.key = ""   # replay never calls the model: without a key no path (shadow checks included) can

    def group_of(self, site: str, cam: str) -> str:
        return f"{site}.{self.cam_group.get(cam, cam)}"

    # -- budget ------------------------------------------------------------
    def _budget_left(self) -> bool:
        if dt.date.today() != self.day:
            self.day, self.spent, self.budget_warned = dt.date.today(), 0.0, False
        return self.spent < self.cfg.max_usd_day

    def _no_credit(self) -> bool:
        return time.monotonic() < self.no_credit_until

    def _note_no_credit(self, v: vision.Verdict | None) -> bool:
        """True (and Hailo-only for CREDIT_RETRY_S) when OpenRouter said the key has no credit left."""
        if v is None or v.ok or not v.error.startswith(NO_CREDIT):
            return False
        if not self._no_credit():
            log.warning("OpenRouter key out of credit (%s); Hailo-only for %.0f min", v.error[:80], CREDIT_RETRY_S / 60)
        self.no_credit_until = time.monotonic() + CREDIT_RETRY_S
        self.stats["no_credit"] += 1
        return True

    # -- NATS --------------------------------------------------------------
    async def setup(self, js) -> None:
        sc = StreamConfig(name=self.cfg.out_stream, subjects=["events.verified.>", "alerts.>"],
                          storage=StorageType.FILE, max_age=self.cfg.out_max_age_s, max_bytes=512 << 20,  # small JSON; the hub reserves bytes per stream
                          discard=DiscardPolicy.OLD, duplicate_window=300,
                          description="cvkit-verify: Tier 2 verdicts and alerts")
        try:
            await js.add_stream(sc)
        except Exception:  # noqa: BLE001  exists with other settings
            await js.update_stream(sc)
        try:
            self.kv = await js.key_value(self.cfg.kv_bucket)
        except Exception:  # noqa: BLE001
            self.kv = await js.create_key_value(bucket=self.cfg.kv_bucket, history=10,
                                                description="cvkit-verify settings (model, rules)")
        if self.cfg.rules_from_config:
            await self.kv.put("rules", dump_rules(self.cfg.rules))
            log.info("KV rules set from the config (%d rule(s))", len(self.cfg.rules))
        else:
            try:
                await self.kv.create("rules", dump_rules(self.cfg.rules))   # seed once; afterwards KV wins
                log.info("seeded KV rules from the config (%d rule(s))", len(self.cfg.rules))
            except Exception:  # noqa: BLE001  already there
                pass
        if self.cache.mode != "off":
            self.cache.load_file()
            await self.refresh_cache(js)
            log.info("vision cache (%s): %d recording(s) for %d camera/family/prompt key(s), recorded for $%.4f",
                     self.cache.mode, self.cache.count, len(self.cache.entries), self.cache.spent)

    async def refresh_cache(self, js) -> None:
        """Replay from the NATS object store: load it again when a new recording was uploaded (deploy.sh)."""
        ref = self.cfg.vision_cache.object
        if self.cache.mode != "replay" or not ref or self.cfg.vision_cache.path:
            return
        digest = await replay.object_digest(js, ref)
        if digest is None or digest == getattr(self, "cache_digest", None):
            return
        data = await replay.load_object(js, ref)
        if data is None:
            return
        fresh = replay.VisionCache(self.cfg.vision_cache)
        fresh.load_lines(data.splitlines())
        self.cache, self.cache_digest = fresh, digest
        log.info("vision cache: %d recording(s) from %s", fresh.count, ref)
        try:
            self.push_kv = await js.key_value(fcm.BUCKET)
        except Exception:  # noqa: BLE001
            self.push_kv = await js.create_key_value(bucket=fcm.BUCKET, history=1,
                                                     description="viewer app devices for push (cvkit-console)")
        self.names_kv = await names.bucket(js)
        try:
            self.subjects_kv = await subjectlib.bucket(js)
        except Exception as ex:  # noqa: BLE001  known subjects are optional
            log.warning("known subjects unavailable: %s", ex)
            self.subjects_kv = None
        await self.refresh_model()

    async def refresh_devices(self) -> None:
        """App devices from KV cvkit_push; forget the ones FCM said are gone."""
        if not self.alerter.fcm:
            return
        for k in list(self.alerter.gone):
            try:
                await self.push_kv.delete(k)
            except Exception:  # noqa: BLE001
                pass
            self.alerter.gone.discard(k)
        try:
            keys = await self.push_kv.keys()
        except Exception:  # noqa: BLE001  empty bucket
            keys = []
        devices = {}
        for k in keys:
            try:
                devices[k] = json.loads((await self.push_kv.get(k)).value)
            except Exception:  # noqa: BLE001
                continue
        if len(devices) != len(self.alerter.devices):
            log.info("app push: %d device(s)", len(devices))
        self.alerter.devices = devices

    async def refresh_model(self) -> None:
        try:
            e = await self.kv.get("model")
            m = e.value.decode().strip()
        except (KeyNotFoundError, KeyDeletedError):   # never set (or deleted): the config's model
            m = ""
        except Exception as ex:  # noqa: BLE001  NATS restarting: keep the model in use, don't drop to the default
            log.warning("model refresh: %s; keeping %s", type(ex).__name__, self.model)
            return
        m = m or self.cfg.model
        if m != self.model:
            log.info("model %s -> %s", self.model, m)
        self.model = m
        try:
            c = parse_cloud((await self.kv.get("cloud")).value)
        except (KeyNotFoundError, KeyDeletedError):
            c = {"enabled": True, "sample_pct": 0.0}
        except Exception as ex:  # noqa: BLE001  bad value or NATS hiccup: keep the current setting
            log.warning("cloud setting: %s; keeping %s", ex, self.cloud)
            c = self.cloud
        if c != self.cloud:
            log.info("cloud %s -> %s", self.cloud, c)
        self.cloud = c
        await self.refresh_devices()
        try:
            self.names = await names.load(self.names_kv)
        except Exception:  # noqa: BLE001  keep the last names
            pass
        if getattr(self, "subjects_kv", None) is not None:
            try:
                self.subjects = await subjectlib.load_all(self.subjects_kv)
            except Exception:  # noqa: BLE001  keep the last ones
                pass
        try:
            e = await self.kv.get("rules")
        except Exception:  # noqa: BLE001  no key: keep the config rules
            return
        if e.revision == getattr(self, "rules_rev", None):
            return
        try:
            rules = parse_rules(e.value)
        except (ValueError, TypeError) as ex:
            log.error("KV rules revision %s is invalid (%s); keeping the current rules", e.revision, ex)
        else:
            self.alerter.rules = rules
            log.info("rules revision %s: %s", e.revision, ", ".join(
                r.name + ("" if r.enabled else " (off)") for r in rules) or "none")
        self.rules_rev = e.revision

    async def snapshot(self, js, doc: dict) -> bytes | None:
        s = doc.get("snapshot") or {}
        if not s.get("subject"):
            return None
        try:
            return (await js.get_last_msg(self.cfg.source_stream, s["subject"], direct=True)).data
        except Exception as ex:  # noqa: BLE001
            log.warning("snapshot %s: %s", s["subject"], ex)
            return None

    # -- the work ----------------------------------------------------------
    def extras(self, doc: dict) -> tuple[dict[str, str], list[dict]]:
        """What the rules want the model to look for on this camera, and the site's known subjects of this family."""
        fam = vision.FAMILY.get(doc["label"], doc["label"])
        now = dt.datetime.now(self.alerter.tz)
        rules = [r for r in self.alerter.rules if r.applies(doc["camera"], fam)]
        # Watch phrases ride on every check, so only those of rules that could fire here and now (camera, family,
        # hours): a "delivery" rule on the parking camera costs nothing on the back-deck camera.
        questions = {r.name: r.watch_for for r in rules if r.watch_for and r.in_hours(now)}
        subs = []
        mode = self.cfg.identify
        known = getattr(self, "subjects", [])
        if mode == "always" or (mode == "rules" and (any(r.subjects or r.unknown_only for r in rules)
                                                    or subjectlib.ignored(known, doc["site"]))):
            for s in subjectlib.for_check(known, doc["site"], fam):
                refs = []
                for r in s["refs"][-subjectlib.REFS_PER_CHECK:]:
                    try:
                        refs.append(base64.b64decode(r["jpeg_b64"]))
                    except (ValueError, KeyError, TypeError):
                        pass
                if refs:
                    subs.append({"name": s["name"], "description": s.get("description", ""), "refs": refs})
        return questions, subs

    def _check(self, jpeg: bytes, doc: dict) -> vision.Verdict:
        if self.cache.mode == "replay":
            raise RuntimeError("replay mode never calls the model")
        claim = self._claim(doc)
        v = vision.verify(self.key, self.model, jpeg, claim, timeout=45, max_tokens=2000, session=self.session)
        if not v.ok and v.error.startswith(STALE_CONN):
            # Usually a pooled keep-alive connection OpenRouter closed while idle: the request never reached the
            # model, so try the same model once more on a fresh connection before giving up on it.
            log.info("%s: %s; retrying", self.model, v.error.split(":")[0])
            v1 = vision.verify(self.key, self.model, jpeg, claim, timeout=45, max_tokens=2000, session=self.session)
            v1.cost += v.cost
            v = v1
        if not v.ok and v.error.startswith(NO_CREDIT):
            return v   # same key for the fallback: it would get 402 too
        if not v.ok and self.cfg.fallback and self.cfg.fallback != self.model:
            log.warning("%s failed (%s); trying %s", self.model, v.error, self.cfg.fallback)
            v2 = vision.verify(self.key, self.cfg.fallback, jpeg, claim, timeout=45, max_tokens=2000,
                               session=self.session)
            v2.cost += v.cost
            v2.fallback_from = self.model
            v = v2
        return v

    def call_claim(self, docs: list[dict]) -> vision.Claim:
        """The watch phrases and known subjects for one multi-box call: everything any of its boxes could need."""
        questions: dict[str, str] = {}
        subs: list[dict] = []
        for d in docs:
            q, ss = self.extras(d)
            questions.update(q)
            subs += [x for x in ss if x["name"] not in {y["name"] for y in subs}]
        return vision.Claim("", 0.0, [0.0, 0.0, 1.0, 1.0], questions=questions, subjects=subs)

    def _check_multi(self, frames: list[vision.Frame], claim: vision.Claim) -> vision.MultiVerdict:
        """``_check`` for every box at once: a stale connection is retried, a failure goes to the fallback model."""
        model = self.cfg.multibox_model or self.model

        def ask(m, reasoning=""):
            return vision.verify_multi(self.key, m, frames, claim, timeout=60, max_tokens=4000, session=self.session,
                                       extra=vision.body_extra(reasoning, self.cfg.private_providers))
        v = ask(model, self.cfg.multibox_reasoning)
        if not v.ok and v.error.startswith(STALE_CONN):
            log.info("%s: %s; retrying", model, v.error.split(":")[0])
            v1 = ask(model, self.cfg.multibox_reasoning)
            v1.cost += v.cost
            v = v1
        if not v.ok and v.error.startswith(NO_CREDIT):
            return v
        if not v.ok and self.cfg.fallback and self.cfg.fallback != model:
            log.warning("%s failed (%s); trying %s", model, v.error, self.cfg.fallback)
            v2 = ask(self.cfg.fallback)
            v2.cost += v.cost
            v2.fallback_from = model
            v = v2
        return v

    def families(self, docs: list[dict]) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = defaultdict(list)
        for d in docs:
            out[vision.FAMILY.get(d["label"], d["label"])].append(d)
        return out

    def _claim(self, doc: dict) -> vision.Claim:
        questions, subs = self.extras(doc)
        return vision.Claim(doc["label"], float(doc.get("max_confidence") or doc.get("confidence") or 0),
                            doc["bbox"], doc["camera"], questions=questions, subjects=subs)

    async def cached_check(self, jpeg: bytes, doc: dict) -> tuple[vision.Verdict | None, str, int]:
        """``[vision_cache]``: the recorded verdict nearest this detection. Replay never calls the model (a miss is
        unverified); record calls it on a miss, under the recording's ``max_usd``, and keeps the answer.
        Returns (verdict or None, reason when None, model calls made)."""
        claim = self._claim(doc)
        fam = vision.FAMILY.get(doc["label"], doc["label"])
        prompt = replay.prompt_key(claim)
        try:
            feats = await asyncio.to_thread(replay.features, jpeg, doc["bbox"])
        except Exception as ex:  # noqa: BLE001  an unreadable snapshot
            return None, f"replay: {type(ex).__name__}", 0
        e, kind, dist = self.cache.lookup(doc["camera"], fam, prompt, feats, doc.get("ts"))
        self.stats[f"replay_{kind}"] += 1
        if e is not None and (kind == "hit" or self.cache.mode == "replay"):   # record: only a close one saves a call
            return replay.verdict_from(e, claim, kind, dist), "", 0
        if self.cache.mode == "replay":
            return None, "no recorded verdict", 0
        if self.cache.over_budget():
            if not self.budget_warned:
                self.budget_warned = True
                log.warning("vision cache: recording has cost $%.4f, cap $%.2f; not calling the model",
                            self.cache.spent, self.cfg.vision_cache.max_usd)
            return None, "recording budget used", 0
        if not self.key:
            return None, "no API key", 0
        if not self._budget_left():
            return None, "daily budget used", 0
        v = await asyncio.to_thread(self._check, jpeg, doc)
        if self._note_no_credit(v):
            return None, "cloud credit used up", 1
        if v.ok:
            self.cache.add(replay.entry(doc["camera"], fam, prompt, feats, v, doc.get("event_id", ""), doc.get("ts", "")))
        else:
            self.cache.spent += v.cost
        return v, "", 1

    async def process(self, js, batch: list[dict]) -> None:
        """Verify a window of start events: per camera group, one call about every box (``multi_box``), or one call
        per (camera group, label family) about its highest-scoring box (the one-box path)."""
        groups: dict[str, list[dict]] = defaultdict(list)
        for d in batch:
            groups[self.group_of(d["site"], d["camera"])].append(d)
        self.stats["events"] += len(batch)
        if not self.cloud["enabled"] or self._no_credit():
            reason = "cloud off" if not self.cloud["enabled"] else "cloud credit used up"
            await asyncio.gather(*(self.hailo_only(js, g, fd, reason) for g, docs in groups.items()
                                   for fd in self.families(docs).values()))
            return
        if self.cfg.multi_box and self.cache.mode == "off":   # [vision_cache] hooks the one-box path only
            await asyncio.gather(*(self.multi(js, g, docs) for g, docs in groups.items()))
        else:
            await asyncio.gather(*(self.one_box(js, g, fd) for g, docs in groups.items()
                                   for fd in self.families(docs).values()))

    async def one_box(self, js, group: str, docs: list[dict]) -> None:
        """The one-box path for one (camera group, label family)."""
        # Check the highest-scoring event first. A real verdict covers the rest of the group (the
        # same object seen by overlapping cameras). A rejection covers only that event: the next
        # one may be a different, real object (a hi-vis vest at 0.64 must not hide a person at 0.55).
        docs = sorted(docs, key=lambda d: -float(d.get("max_confidence") or d.get("confidence") or 0))
        checks = 0
        while docs:
            rep = docs[0]
            if checks >= self.cfg.max_checks_per_group:
                self.stats["unverified"] += 1
                await self.publish(js, group, docs, rep, None, "unverified", "check limit", None)
                return
            jpeg = await self.snapshot(js, rep)
            v: vision.Verdict | None = None
            status = "unverified"
            if jpeg is None:
                reason = "no snapshot"
            elif self.cache.mode != "off":
                v, reason, called = await self.cached_check(jpeg, rep)
                checks += called
                if v is not None:
                    self.stats["calls"] += called
                    self.spent += v.cost
                    status = "verified" if v.ok else "unverified"
                    reason = "" if v.ok else v.error
            elif not self.key:
                reason = "no API key"
            elif not self._budget_left():
                reason = "daily budget used"
                if not self.budget_warned:
                    self.budget_warned = True
                    log.warning("daily budget $%.2f used; publishing unverified", self.cfg.max_usd_day)
            else:
                v = await asyncio.to_thread(self._check, jpeg, rep)
                checks += 1
                if self._note_no_credit(v):
                    self.stats["calls"] += 1
                    await self.hailo_only(js, group, docs, "cloud credit used up", jpeg=jpeg)
                    return
                self.spent += v.cost
                self.stats["calls"] += 1
                status = "verified" if v.ok else "unverified"
                reason = "" if v.ok else v.error
            self.stats[status] += 1
            if v is not None and v.ok and not v.real:
                await self.publish(js, group, [rep], rep, v, status, reason, jpeg)
                docs = docs[1:]
                continue
            await self.publish(js, group, docs, rep, v, status, reason, jpeg)
            return

    @staticmethod
    def score(d: dict) -> float:
        return float(d.get("max_confidence") or d.get("confidence") or 0)

    @staticmethod
    def _apart(a: dict, b: dict) -> float:
        """Seconds between two events (0 when a time is missing)."""
        try:
            return (dt.datetime.fromisoformat(a["ts"]) - dt.datetime.fromisoformat(b["ts"])).total_seconds()
        except (KeyError, TypeError, ValueError):
            return 0.0

    async def multi(self, js, group: str, docs: list[dict]) -> None:
        """Every box of one camera group's window in one call (more than ``max_boxes``: another call, up to
        ``max_checks_per_group``). Each camera's boxes are drawn on its highest-scoring event's snapshot; each box's
        crop comes from its own snapshot, so a box a few seconds away from the frame is still judged on what it saw."""
        docs = sorted(docs, key=lambda d: -self.score(d))
        if not self.key or not self._budget_left():
            # nothing can be asked: the one-box path publishes them unverified (with the reason), as before
            await asyncio.gather(*(self.one_box(js, group, fd) for fd in self.families(docs).values()))
            return
        snaps = await asyncio.gather(*(self.snapshot(js, d) for d in docs))
        jp = {d["event_id"]: j for d, j in zip(docs, snaps)}
        base: dict[str, tuple[dict, bytes]] = {}
        for d in docs:
            if jp[d["event_id"]] is not None and d["camera"] not in base:
                base[d["camera"]] = (d, jp[d["event_id"]])
        lost = [d for d in docs if d["camera"] not in base]
        if lost:   # no frame at all for their camera: the one-box path says "no snapshot"
            await asyncio.gather(*(self.one_box(js, group, fd) for fd in self.families(lost).values()))
        docs = [d for d in docs if d["camera"] in base]
        calls = 0
        while docs:
            chunk, docs = docs[: max(1, self.cfg.max_boxes)], docs[max(1, self.cfg.max_boxes):]
            if calls >= self.cfg.max_checks_per_group or not self._budget_left():
                why = "check limit" if calls >= self.cfg.max_checks_per_group else "daily budget used"
                rest = chunk + docs
                self.stats["unverified"] += len(rest)
                await self.publish_many(js, group, rest, {d["event_id"]: (None, "unverified", why) for d in rest},
                                        None, None, jp)
                return
            frames = []
            for cam in dict.fromkeys(d["camera"] for d in chunk):   # the top-scoring camera first
                bd, bj = base[cam]
                frames.append(vision.Frame(cam, bj, [
                    vision.Box(d["event_id"], d["label"], self.score(d), d["bbox"], jpeg=jp[d["event_id"]] or bj,
                               dt_s=self._apart(d, bd)) for d in chunk if d["camera"] == cam]))
            order = [d for f in frames for b in f.boxes for d in chunk if d["event_id"] == b.key]
            mv = await asyncio.to_thread(self._check_multi, frames, self.call_claim(chunk))
            calls += 1
            self.stats["calls"] += 1
            self.stats["multi_calls"] += 1
            if self._note_no_credit(mv):
                await asyncio.gather(*(self.hailo_only(js, group, fd, "cloud credit used up")
                                       for fd in self.families(chunk + docs).values()))
                return
            self.spent += mv.cost
            res: dict[str, tuple] = {}
            for n, d in enumerate(order, 1):
                v = mv.boxes.get(n) if mv.ok else None
                if v is not None:
                    v.model, v.fallback_from, v.seconds = mv.model, mv.fallback_from, mv.seconds
                    v.people, v.others = mv.people, mv.others
                    res[d["event_id"]] = (v, "verified", "")
                elif not mv.ok:
                    res[d["event_id"]] = (None, "unverified", mv.error)
            # boxes the model left out (or numbered wrongly): one-box checks while the limit allows, else unverified
            for d in order:
                if d["event_id"] in res:
                    continue
                self.stats["skipped_boxes"] += 1
                if calls < self.cfg.max_checks_per_group and self._budget_left():
                    v = await asyncio.to_thread(self._check, jp[d["event_id"]] or base[d["camera"]][1], d)
                    calls += 1
                    self.stats["calls"] += 1
                    self.spent += v.cost
                    res[d["event_id"]] = (v, "verified" if v.ok else "unverified", "" if v.ok else v.error, "own call")
                else:
                    res[d["event_id"]] = (None, "unverified", "the model skipped this box")
            for r in res.values():
                self.stats[r[1]] += 1
            log.info("%s: %d box(es) in one call, %s, $%.5f, %d+%d tokens, %.1f s%s", group, len(order), mv.model,
                     mv.cost, mv.tokens_in, mv.tokens_out, mv.seconds, "" if mv.ok else f" ({mv.error})")
            await self.publish_many(js, group, order, res, mv, uuid.uuid4().hex[:16], jp)

    async def publish_many(self, js, group: str, docs: list[dict], res: dict[str, tuple],
                           mv: vision.MultiVerdict | None, call_id: str | None, jp: dict[str, bytes | None]) -> None:
        """Publish each event of one multi-box call with its own verdict and raise at most one alert per rule.

        ``res``: event id -> (verdict | None, status, reason[, "own call"]). The call's cost sits on the first event
        of the call; the others carry 0 and the same ``call_id``, and list each other in ``checked_together``."""
        known = getattr(self, "subjects", [])
        site = docs[0]["site"]
        items = []
        others_given = False
        for d in docs:
            v, status = res[d["event_id"]][:2]
            ok = bool(v and v.ok)
            it = {"skip": ok and not v.real, "camera": d["camera"],
                  "label": v.label if ok else vision.FAMILY.get(d["label"], d["label"]),
                  "confidence": v.confidence if ok else 0.0, "verified": status == "verified",
                  "answers": v.answers if ok else None, "subject": v.subject if ok else None,
                  "checked": status == "verified", "others": None}
            if ok and v.real and not others_given:
                # what is outside every box belongs to the frame, not to one box: offer it to one rule check only
                it["others"], others_given = v.others, True
            items.append(it)
        fired, whys = self.alerter.decide_many(group, items, site, subjectlib.ignored(known, site))
        together = [d["event_id"] for d in docs if len(res[d["event_id"]]) < 4] if mv is not None else []
        first = together[0] if together else None
        for d, it, why in zip(docs, items, whys):
            eid = d["event_id"]
            v, status, reason = res[eid][:3]
            own = len(res[eid]) > 3
            out = self.verified_doc(group, d, d, v, status, reason, why)
            if own:
                out["cost"] = round(v.cost, 6) if v else 0
            elif mv is not None:
                out["cost"] = round(mv.cost, 6) if eid == first else 0
                out["latency_s"] = round(mv.seconds, 2)
                out["call_id"] = call_id
                out["checked_together"] = [x for x in together if x != eid]
                out["call"] = {"boxes": len(together), "tokens_in": mv.tokens_in, "tokens_out": mv.tokens_out,
                               "cost": round(mv.cost, 6)}
            await js.publish(f"events.verified.{d['site']}.{d['camera']}", json.dumps(out).encode(),
                             headers={"Nats-Msg-Id": f"{eid}:verified"})
            self.stats["dropped" if it["skip"] else "kept"] += 1
            if it["skip"]:
                log.info("%s %s rejected: %s", d["camera"], d["label"], v.description if v else "")
            elif why and why["by"] != "cooldown":
                self.stats["suppressed"] += 1
                log.info("%s %s not alerted: %s", d["camera"], it["label"], json.dumps(why))
        ignored = list(dict.fromkeys(w["subject"] for w in whys if w and w["by"] == "subject"))
        for rule, idx in fired:
            await self.alert_many(js, rule, [docs[i] for i in idx], [res[docs[i]["event_id"]] for i in idx],
                                  [items[i] for i in idx], mv, ignored, jp)

    async def alert_many(self, js, rule: Rule, docs: list[dict], res: list[tuple], items: list[dict],
                         mv: vision.MultiVerdict | None, ignored: list[str], jp: dict[str, bytes | None]) -> None:
        """One alert for every box that matched ``rule`` in one call: "2 people and a white van on Parking"."""
        rep, (v0, status) = docs[0], res[0][:2]
        ok0 = bool(v0 and v0.ok)
        site = rep["site"]
        cams = sorted({d["camera"] for d in docs})
        shown = [names.label(getattr(self, "names", {}), site, c) for c in cams]
        parts, label = [], None
        for d, r, it in zip(docs, res, items):
            v = r[0] if (r[0] and r[0].ok) else None
            lab = it["label"]
            if lab not in rule.labels and it.get("others"):
                # matched on what the model saw outside the boxes (Rule.include_others): name that
                lab = next(f for f in rule.labels if (it["others"] or {}).get(f))
                parts.append((lab, None, vision.others_text(it["others"])))
            else:
                parts.append((lab, v.subject if v else None, v.detail if v else ""))
            label = label or lab
        phrase = " ".join(rule.watch_for.split())
        matched = [phrase] if rule.watch_for and any(r[0] and r[0].ok and phrase in r[0].matches for r in res) else []
        what = summarise(parts)
        if matched:
            one = v0.detail or v0.description if (len(docs) == 1 and ok0) else what
            title = f"{rule.name}: {(one or matched[0]).rstrip('.')}, {', '.join(shown)}"
        else:
            title = (f"cvkit {site}: {what} on {', '.join(shown)}"
                     + {"verified": ""}.get(status, " (unverified)"))
        reason = res[0][2]
        text = (mv.description if (mv is not None and mv.ok and mv.description) else v0.description if ok0
                else f"Tier 1 saw {', '.join(dict.fromkeys(d['label'] for d in docs))} ({reason})")
        if ignored:
            text += f" Not alerted: {', '.join(ignored)} (known)."
        local = dt.datetime.fromisoformat(rep["ts"]).astimezone(self.alerter.tz).strftime("%H:%M:%S")
        text = f"{local} {text}"
        alert = {"schema": "cvkit.alert.v1", "rule": rule.name, "site": site, "cameras": cams, "camera_names": shown,
                 "label": label, "status": status, "title": title, "text": text, "event_id": rep["event_id"],
                 "ts": rep["ts"], "snapshot": rep.get("snapshot"), "verdict": self.verdict_doc(v0),
                 "matched": matched[0] if matched else None, "event_ids": [d["event_id"] for d in docs],
                 "boxes": [{"event_id": d["event_id"], "camera": d["camera"], "label": p[0], "subject": p[1],
                            "detail": p[2] or None} for d, p in zip(docs, parts)],
                 "ignored": ignored or None}
        sinks = await asyncio.to_thread(self.alerter.push, title, text, jp.get(rep["event_id"]), alert)
        alert["sinks"] = sinks
        await js.publish(f"alerts.{site}.{rep['camera']}", json.dumps(alert).encode(),
                         headers={"Nats-Msg-Id": f"{rep['event_id']}:alert"})
        self.stats["alerts"] += 1
        log.info("ALERT %s: %s (%s)", title, text, ",".join(sinks) or "nats only")

    async def hailo_only(self, js, group: str, docs: list[dict], reason: str = "cloud off",
                         jpeg: bytes | None = None) -> None:
        """Cloud off (or no credit): the Hailo's detection decides. With the cloud off, optionally sample one in
        ``sample_pct`` for a shadow check."""
        docs = sorted(docs, key=lambda d: -float(d.get("max_confidence") or d.get("confidence") or 0))
        rep = docs[0]
        if jpeg is None:
            jpeg = await self.snapshot(js, rep)
        self.stats["hailo"] += len(docs)
        await self.publish(js, group, docs, rep, None, "hailo", reason, jpeg)
        if (jpeg is None or not self.key or self.cloud["enabled"] or self._no_credit()
                or random.random() * 100 >= self.cloud["sample_pct"] or not self._budget_left()):
            return
        # In the background: the next window's alerts must not wait for a measurement.
        t = asyncio.create_task(self.shadow(js, group, rep, jpeg))
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)

    async def shadow(self, js, group: str, rep: dict, jpeg: bytes) -> None:
        try:
            v = await asyncio.to_thread(self._check, jpeg, rep)
            self.spent += v.cost
            self.stats["calls"] += 1
            self.stats["shadow"] += 1
            out = self.verified_doc(group, rep, rep, None, "hailo", "cloud off")
            out["cost"] = round(v.cost, 6)
            out["shadow"] = {"ok": v.ok, "real": v.real if v.ok else None, "label": v.label, "confidence": v.confidence,
                             "description": v.description, "others": v.others, "model": v.model, "cost": round(v.cost, 6),
                             "latency_s": round(v.seconds, 2), "error": v.error}
            await js.publish(f"events.verified.{rep['site']}.{rep['camera']}", json.dumps(out).encode(),
                             headers={"Nats-Msg-Id": f"{rep['event_id']}:shadow"})
        except Exception:  # noqa: BLE001  a measurement; never let it take the service down
            log.exception("shadow check of %s failed", rep.get("event_id"))

    @staticmethod
    def verdict_doc(v: vision.Verdict | None) -> dict | None:
        if not (v and v.ok):
            return None
        return {"real": v.real, "label": v.label, "people": v.people, "confidence": v.confidence,
                "description": v.description, "others": v.others, "detail": v.detail or None, "subject": v.subject,
                "checks": v.answers or None, "matches": v.matches or None}

    @staticmethod
    def replayed(v: vision.Verdict | None) -> dict | None:
        """How a replayed verdict was found (replay.py), so the console can say it wasn't asked live."""
        return v.cached if (v is not None and v.ok and v.cached) else None

    def verified_doc(self, group: str, d: dict, rep: dict, v: vision.Verdict | None, status: str, reason: str,
                     suppressed: dict | None = None) -> dict:
        ok = bool(v and v.ok)
        verdict = self.verdict_doc(v)
        return {"schema": "cvkit.verified.v1", "event_id": d["event_id"], "site": d["site"],
                "camera": d["camera"], "edge": d.get("edge"), "ts": d["ts"],
                "verified_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds"),
                "claim": {"label": d["label"], "confidence": d.get("max_confidence"), "bbox": d["bbox"],
                          "model": d.get("model")},
                "mode": "hailo" if status == "hailo" else "cloud",
                "status": status, "reason": reason, "real": v.real if ok else None, "verdict": verdict,
                "model": v.model if v else None, "fallback_from": v.fallback_from if v else None,
                # the call's cost sits on the event that was sent; events deduped onto it cost nothing extra
                "cost": round(v.cost, 6) if (v and d is rep) else 0,
                "latency_s": round(v.seconds, 2) if v else None, "group": group,
                "replayed": self.replayed(v),
                "dedupe_of": None if d is rep else rep["event_id"], "snapshot": rep.get("snapshot"),
                # why a real detection that matched a rule didn't alert (a don't-alert subject, a watch phrase
                # still there from earlier, the rule's cooldown); None when it alerted or no rule matched
                "suppressed": suppressed}

    async def publish(self, js, group: str, docs: list[dict], rep: dict, v: vision.Verdict | None,
                      status: str, reason: str, jpeg: bytes | None) -> None:
        real = v.real if (v and v.ok) else None
        label = v.label if (v and v.ok) else vision.FAMILY.get(rep["label"], rep["label"])
        verdict = self.verdict_doc(v)
        hailo = status == "hailo"
        conf = (v.confidence if (v and v.ok)
                else float(rep.get("max_confidence") or rep.get("confidence") or 0) if hailo else 0.0)
        rule, why = None, None
        if real is not False:
            # Decide before publishing the verified events, so they can say why they didn't alert.
            # Hailo-only counts as a decision (rules match on the Tier 1 score), not as "couldn't verify".
            rule, why = self.alerter.decide(
                rep["camera"], group, label, conf, status == "verified" or hailo,
                answers=v.answers if (v and v.ok) else None, subject=v.subject if (v and v.ok) else None,
                checked=status == "verified", site=rep["site"],
                ignored=subjectlib.ignored(getattr(self, "subjects", []), rep["site"]),
                others=v.others if (v and v.ok) else None)
        for d in docs:
            out = self.verified_doc(group, d, rep, v, status, reason, why)
            await js.publish(f"events.verified.{d['site']}.{d['camera']}", json.dumps(out).encode(),
                             headers={"Nats-Msg-Id": f"{d['event_id']}:verified"})
        self.stats["dropped" if real is False else "kept"] += len(docs)
        if real is False:
            log.info("%s %s rejected: %s", rep["camera"], rep["label"], v.description if v else "")
            return
        if not rule:
            if why and why["by"] != "cooldown":
                self.stats["suppressed"] += 1
                log.info("%s %s not alerted: %s", rep["camera"], label, json.dumps(why))
            return
        if label not in rule.labels:
            # the rule matched on something the model saw elsewhere in the frame (Rule.include_others): name that
            label = next(f for f in rule.labels if (v.others or {}).get(f))
        cams = sorted({d["camera"] for d in docs})
        shown = [names.label(getattr(self, "names", {}), rep["site"], c) for c in cams]
        what = (v.subject or v.detail) if (v and v.ok and (v.subject or v.detail)) else label
        matched = [w for w in (v.matches if (v and v.ok) else []) if w == " ".join(rule.watch_for.split())]
        if matched:
            # "Delivery: white van with green markings, Parking": the rule says what it means, the model what it saw
            title = f"{rule.name}: {(v.detail or v.description or matched[0]).rstrip('.')}, {', '.join(shown)}"
        else:
            title = f"cvkit {rep['site']}: {what} on {', '.join(shown)}" + {"verified": "", "hailo": " (edge only)"}.get(status, " (unverified)")
        text = (v.description if (v and v.ok) else
                f"Edge detector saw {rep['label']} ({conf:.0%})" if hailo else f"Tier 1 saw {rep['label']} ({reason})")
        local = dt.datetime.fromisoformat(rep["ts"]).astimezone(self.alerter.tz).strftime("%H:%M:%S")
        text = f"{local} {text}"
        alert = {"schema": "cvkit.alert.v1", "rule": rule.name, "site": rep["site"], "cameras": cams, "camera_names": shown,
                 "label": label, "status": status, "title": title, "text": text, "event_id": rep["event_id"], "ts": rep["ts"],
                 "snapshot": rep.get("snapshot"), "verdict": verdict, "matched": matched[0] if matched else None,
                 "replayed": self.replayed(v)}
        sinks = await asyncio.to_thread(self.alerter.push, title, text, jpeg, alert) if self.cfg.push else []
        alert["sinks"] = sinks
        await js.publish(f"alerts.{rep['site']}.{rep['camera']}", json.dumps(alert).encode(),
                         headers={"Nats-Msg-Id": f"{rep['event_id']}:alert"})
        self.stats["alerts"] += 1
        log.info("ALERT %s: %s (%s)", title, text, ",".join(sinks) or "nats only")

    async def run(self) -> None:
        nc = await nats.connect(self.cfg.nats_url, name="cvkit-verify", max_reconnect_attempts=-1)
        js = nc.jetstream()
        await self.setup(js)
        sub = await js.pull_subscribe(self.cfg.subject, durable=self.cfg.durable, stream=self.cfg.source_stream,
                                      config=ConsumerConfig(deliver_policy=DeliverPolicy.NEW, ack_wait=120,
                                                            max_ack_pending=2000))
        log.info("multi-box: %s", f"{self.cfg.multibox_model or 'the main model'}"
                 + (f", reasoning {self.cfg.multibox_reasoning}" if self.cfg.multibox_reasoning else "")
                 if self.cfg.multi_box else "off (one box per call)")
        log.info("verifying %s from %s with %s (budget $%.2f/day, %d group(s), %d rule(s))", self.cfg.subject,
                 self.cfg.source_stream, self.model, self.cfg.max_usd_day, len(self.cfg.groups), len(self.cfg.rules))
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for s in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(s, stop.set)
        last_status = last_model = time.monotonic()
        while not stop.is_set():
            window_end = time.monotonic() + self.cfg.batch_window_s
            batch, msgs = [], []
            while time.monotonic() < window_end and not stop.is_set():
                try:
                    got = await sub.fetch(200, timeout=max(0.1, window_end - time.monotonic()))
                except nats.errors.TimeoutError:
                    continue
                for m in got:
                    msgs.append(m)
                    try:
                        d = json.loads(m.data)
                    except ValueError:
                        continue
                    if d.get("kind") == "start" and float(d.get("max_confidence") or 0) >= self.cfg.min_tier1_confidence:
                        batch.append(d)
            if batch:
                try:
                    await self.process(js, batch)
                except Exception:  # noqa: BLE001  keep going; the events are redelivered after ack_wait
                    log.exception("processing %d event(s) failed", len(batch))
                    for m in msgs:
                        await m.nak(delay=30)
                    continue
            for m in msgs:
                await m.ack()
            now = time.monotonic()
            if now - last_model > 15:
                last_model = now
                await self.refresh_model()
                try:
                    await self.refresh_cache(js)
                except Exception as ex:  # noqa: BLE001  keep the recordings in use
                    log.warning("vision cache refresh: %s", ex)
            if now - last_status > self.cfg.status_interval_s:
                last_status = now
                self._budget_left()   # roll the day over even when idle
                doc = {"model": self.model, "spent_today": round(self.spent, 4), "budget": self.cfg.max_usd_day,
                       "cloud": self.cloud, "no_credit": self._no_credit(), **self.stats}
                if self.cache.mode != "off":
                    doc["vision_cache"] = {"mode": self.cache.mode, "recordings": self.cache.count,
                                           "recorded_usd": round(self.cache.spent, 4)}
                log.info("status %s", json.dumps(doc))
                await nc.publish("verify.status", json.dumps(doc).encode())
        await nc.drain()


def parse_cloud(raw: bytes | str) -> dict:
    """The KV ``cloud`` setting from untrusted JSON; raises ValueError when it isn't one."""
    d = json.loads(raw)
    if not isinstance(d, dict):
        raise ValueError("cloud setting must be a JSON object")
    pct = float(d.get("sample_pct") or 0)
    return {"enabled": bool(d.get("enabled", True)), "sample_pct": min(100.0, max(0.0, pct))}


def main() -> None:
    ap = argparse.ArgumentParser(prog="cvkit-verify", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", default="/etc/cvkit-verify/config.toml")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(Verifier(load(a.config)).run())


if __name__ == "__main__":
    main()
