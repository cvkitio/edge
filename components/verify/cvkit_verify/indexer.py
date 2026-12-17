"""cvkit-indexer: keep the search index (search.py) in step with the hub's streams.

Durable JetStream pull consumers, so it backfills from whatever the streams still hold on its first start and resumes
where it stopped after a restart:

  DETECT    ``events.>`` only (never ``snapshots.>``: the index holds text and numbers, not images)
              events.detect.*   start/end of a Tier 1 event: labels, score, box, motion-vector summary
              events.clip.*     the clip file that holds an event
              events.motion.*   a motion-gate episode (on close): one document in ``<prefix>-gates-<month>``
  VERIFIED  events.verified.*   the vision model's verdict and its description (the main text people search)
            alerts.*            the rule that alerted, and its message
  KV cvkit_console              review marks and tags (watched)
  KV cvkit_cameras              camera names (watched), stored with each new event so a name finds its events

Every document is keyed on its event id, so a start event, its end, its verdict and its alert update the same one, and
replaying a stream rewrites the same documents. Each source writes only its own fields (search.py), so the order
they arrive in doesn't matter. One index per month; once a day months older than ``retention_months`` are deleted.

Messages are read in small batches with a pause between them: the DETECT stream is mostly snapshot JPEGs and the hub's
nats-server has been OOM-killed by aggressive replays before (see console.py ``_count_detect``).

  cvkit-indexer -c /etc/cvkit-verify/config.toml     (the [indexer] table; CVKIT_SEARCH_URL says where the index is)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import time
import tomllib
from collections import OrderedDict
from dataclasses import dataclass

import nats
from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy

from . import search as searchlib
from .console import detect_event
from .search import Op

log = logging.getLogger("cvkit_indexer")
FAMILIES = ("person", "vehicle", "bicycle", "animal")


@dataclass
class IndexerConfig:
    nats_url: str = "nats://nats.cvkit:4222"
    detect_stream: str = "DETECT"
    verified_stream: str = "VERIFIED"
    durable_prefix: str = "cvkit-indexer"
    review_kv: str = "cvkit_console"
    names_kv: str = "cvkit_cameras"
    batch: int = 200
    pause_s: float = 0.5
    retention_months: int = searchlib.RETENTION_MONTHS
    gates: bool = True


def load(path: str) -> IndexerConfig:
    d = tomllib.load(open(path, "rb")) if path and os.path.exists(path) else {}
    c = dict(d.get("indexer", {}))
    cfg = IndexerConfig(**{k: v for k, v in c.items() if k in IndexerConfig.__dataclass_fields__})
    cfg.nats_url = os.environ.get("NATS_URL") or c.get("nats_url") or d.get("nats_url") or cfg.nats_url
    return cfg


# -- documents from messages (pure: tested without NATS) ----------------------------------------------------------
def box_fields(bbox) -> dict:
    """Area (share of the frame) and where in the frame, e.g. "bottom left", from a normalised [x1, y1, x2, y2]."""
    try:
        x1, y1, x2, y2 = (float(v) for v in bbox)
    except (TypeError, ValueError):
        return {}
    cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
    row = "top" if cy < 1 / 3 else "middle" if cy < 2 / 3 else "bottom"
    col = "left" if cx < 1 / 3 else "centre" if cx < 2 / 3 else "right"
    return {"bbox": [x1, y1, x2, y2], "box_area": round(max(0.0, x2 - x1) * max(0.0, y2 - y1), 4),
            "box_where": f"{row} {col}"}


def _clean(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


class Builder:
    """Turns stream messages into partial documents. Remembers each event's month, so a clip or an alert updates the
    document in the right monthly index."""

    def __init__(self, cap: int = 50_000):
        self.months: OrderedDict[str, str] = OrderedDict()
        self.cap = cap
        self.names: dict[str, str] = {}   # "<site>.<camera>" -> friendly name

    def remember(self, eid: str, month: str | None) -> None:
        if not month:
            return
        self.months[eid] = month
        self.months.move_to_end(eid)
        while len(self.months) > self.cap:
            self.months.popitem(last=False)

    def camera_name(self, site: str, cam: str) -> str | None:
        return self.names.get(f"{site}.{cam}")

    def ops(self, subject: str, doc: dict) -> list[Op]:
        if subject.startswith("events.detect."):
            return self.detect(doc)
        if subject.startswith("events.verified."):
            return self.verified(doc)
        if subject.startswith("alerts."):
            return self.alert(doc)
        if subject.startswith("events.clip."):
            return self.clip(doc)
        if subject.startswith("events.motion."):
            return self.gate(doc)
        return []

    def detect(self, doc: dict) -> list[Op]:
        eid = doc.get("event_id")
        if not eid or doc.get("kind") not in ("start", "end"):
            return []
        ts = doc.get("first_seen") or doc.get("ts")
        month = searchlib.month_of(ts)
        if not month:
            return []
        self.remember(eid, month)
        src = detect_event({**doc, "kind": "start", "ts": ts})
        mv = doc.get("mv") or {}
        site, cam = doc.get("site", ""), doc.get("camera", "")
        f = {"event_id": eid, "site": site, "camera": cam, "edge": doc.get("edge"), "ts": ts,
             "last_seen": doc.get("last_seen"), "duration_s": doc.get("duration_s"), "claim_label": doc.get("label"),
             "confidence": doc.get("max_confidence", doc.get("confidence")),
             "mv_travel": mv.get("travel"), "mv_eff": mv.get("eff"), "mv_sway": mv.get("sway"),
             "camera_name": self.camera_name(site, cam), "src_detect": src, **box_fields(doc.get("bbox"))}
        return [Op("events", eid, month, _clean(f))]

    def verified(self, doc: dict) -> list[Op]:
        eid = doc.get("event_id")
        month = searchlib.month_of(doc.get("ts"))
        if not eid or not month:
            return []
        self.remember(eid, month)
        v = doc.get("verdict") or {}
        claim = doc.get("claim") or {}
        others = v.get("others") or {}
        site, cam = doc.get("site", ""), doc.get("camera", "")
        f = {"event_id": eid, "site": site, "camera": cam, "edge": doc.get("edge"), "ts": doc.get("ts"),
             "claim_label": claim.get("label"), "status": doc.get("status") or "unverified", "reason": doc.get("reason"),
             "real": doc.get("real"), "verdict_label": v.get("label"), "verdict_confidence": v.get("confidence"),
             "people": v.get("people"), "description": v.get("description"), "detail": v.get("detail"),
             "subject": v.get("subject"), "model": doc.get("model"), "cost": doc.get("cost"),
             "others": [k for k in FAMILIES if isinstance(others.get(k), (int, float)) and others[k] > 0] or None,
             "camera_name": self.camera_name(site, cam), "src_verified": doc}
        if claim.get("bbox"):
            f.update({k: v_ for k, v_ in box_fields(claim["bbox"]).items() if k != "bbox"})
        return [Op("events", eid, month, _clean(f))]

    def alert(self, doc: dict) -> list[Op]:
        eid = doc.get("event_id")
        month = self.months.get(eid) or searchlib.month_of(doc.get("ts"))
        if not eid or not month:
            return []
        return [Op("events", eid, month, _clean({"event_id": eid, "site": doc.get("site"), "alert_rule": doc.get("rule"),
                                                 "alert_text": doc.get("text"), "alert_src": doc}))]

    def clip(self, doc: dict) -> list[Op]:
        f = _clean({"clip_file": doc.get("file"), "clip_source": doc.get("source")})
        return [Op("events", e, self.months.get(e), dict(f)) for e in doc.get("events") or [] if isinstance(e, str)]

    def gate(self, doc: dict) -> list[Op]:
        """A motion-gate episode, once it has closed (the close message has its length and motion-vector summary)."""
        if doc.get("kind") != "close" or not isinstance(doc.get("ts"), (int, float)):
            return []
        site, cam, closed = doc.get("site", ""), doc.get("camera", ""), float(doc["ts"])
        opened = closed - float(doc.get("open_s") or 0)
        month = searchlib.month_of(opened)
        mv = doc.get("mv") or {}
        iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t * 1000) % 1000:03d}+00:00"
        f = {"site": site, "camera": cam, "edge": doc.get("edge"), "ts": iso(opened), "closed": iso(closed),
             "open_s": doc.get("open_s"), "mode": doc.get("mode"), "mv_frames": mv.get("frames"),
             "mv_max_travel": mv.get("max_travel"), "mv_max_travel_blob": mv.get("max_travel_blob"),
             "mv_mean_sway": mv.get("mean_sway"), "mv_mean_jitter": mv.get("mean_jitter")}
        return [Op("gates", f"{site}.{cam}.{closed:.3f}", month, _clean(f))] if month else []


def review_op(eid: str, value: bytes | None) -> Op:
    """A review mark from KV cvkit_console (None: deleted). No mark is stored as null, so "not reviewed" finds it."""
    try:
        d = json.loads(value) if value else {}
    except ValueError:
        d = {}
    return Op("events", eid, None, {"review_mark": d.get("mark") or None, "review_note": d.get("note") or None,
                                    "tags": d.get("tags") or None})


# -- the service ----------------------------------------------------------------------------------------------------
class Indexer:
    def __init__(self, cfg: IndexerConfig, index: searchlib.Index):
        self.cfg = cfg
        self.index = index
        self.b = Builder()
        self.done = {"messages": 0, "written": 0}
        self.caught_up = {"detect": asyncio.Event(), "verified": asyncio.Event()}

    async def write(self, ops: list[Op]) -> int:
        """Write until it works: a message is acked only once its documents are in the index."""
        delay = 2.0
        while True:
            try:
                n = await self.index.upsert(ops)
                self.done["written"] += n
                return n
            except searchlib.SearchUnavailable as ex:
                log.warning("index: %s; retrying in %.0f s", ex, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    async def consume(self, stream: str, filt: str | None, name: str) -> None:
        durable = f"{self.cfg.durable_prefix}-{name}"
        while True:
            try:
                try:
                    await self.js.consumer_info(stream, durable)
                except nats.js.errors.NotFoundError:
                    await self.js.add_consumer(stream, ConsumerConfig(
                        durable_name=durable, ack_policy=AckPolicy.ALL, deliver_policy=DeliverPolicy.ALL,
                        filter_subject=filt, ack_wait=120, max_ack_pending=self.cfg.batch * 4,
                        description="cvkit-indexer: search index"))
                    log.info("created durable %s on %s (%s): backfilling from the start", durable, stream, filt or "all")
                sub = await self.js.pull_subscribe_bind(durable, stream)
                while True:
                    try:
                        msgs = await sub.fetch(self.cfg.batch, timeout=5)
                    except nats.errors.TimeoutError:
                        self.caught_up[name].set()   # nothing left to read: the backfill is done
                        continue
                    if not msgs:
                        self.caught_up[name].set()
                        continue
                    ops = []
                    for m in msgs:
                        if not self.cfg.gates and m.subject.startswith("events.motion."):
                            continue
                        try:
                            ops += self.b.ops(m.subject, json.loads(m.data))
                        except (ValueError, TypeError, AttributeError):
                            continue
                    await self.write(ops)
                    await msgs[-1].ack()      # AckPolicy.ALL: everything up to here
                    self.done["messages"] += len(msgs)
                    await asyncio.sleep(self.cfg.pause_s)
            except Exception as ex:  # noqa: BLE001  NATS restarting: the durable resumes after the last ack
                log.warning("%s on %s: %s; resuming in 10 s", durable, stream, type(ex).__name__)
                await asyncio.sleep(10)

    async def watch(self, bucket: str, on_entry, after_backfill: bool = False) -> None:
        if after_backfill:   # a review mark updates its event's document, so that has to be there first
            await asyncio.gather(*(e.wait() for e in self.caught_up.values()))
            log.info("backfill done: watching %s", bucket)
        while True:
            try:
                kv = await self.js.key_value(bucket)
                w = await kv.watchall()
                async for e in w:
                    if e is not None:
                        await on_entry(e)
            except Exception as ex:  # noqa: BLE001  bucket not there yet, or NATS restarting
                log.info("watch %s: %s; again in 30 s", bucket, type(ex).__name__)
            await asyncio.sleep(30)

    async def on_review(self, e) -> None:
        deleted = e.operation in ("DEL", "PURGE") or not e.value
        await self.write([review_op(e.key, None if deleted else e.value)])

    async def on_name(self, e) -> None:
        try:
            n = str(json.loads(e.value).get("name", "")).strip() if e.value else ""
        except ValueError:
            n = ""
        if n:
            self.b.names[e.key] = n
        else:
            self.b.names.pop(e.key, None)

    async def retention(self) -> None:
        while True:
            try:
                gone = await self.index.drop_before(searchlib.oldest_kept(months=self.cfg.retention_months))
                if gone:
                    log.info("retention: deleted %s", ", ".join(gone))
            except searchlib.SearchUnavailable as ex:
                log.warning("retention: %s", ex)
            await asyncio.sleep(86400)

    async def report(self) -> None:
        while True:
            await asyncio.sleep(60)
            pending = {}
            for stream, name in ((self.cfg.detect_stream, "detect"), (self.cfg.verified_stream, "verified")):
                try:
                    pending[name] = (await self.js.consumer_info(stream, f"{self.cfg.durable_prefix}-{name}")).num_pending
                except Exception:  # noqa: BLE001
                    pending[name] = None
            log.info("read %d message(s), wrote %d document(s); still to read: %s", self.done["messages"],
                     self.done["written"], pending)

    async def run(self) -> None:
        while True:
            try:
                await self.index.ensure()
                break
            except searchlib.SearchUnavailable as ex:
                log.warning("search index not ready (%s); again in 10 s", ex)
                await asyncio.sleep(10)
        self.nc = await nats.connect(self.cfg.nats_url, name="cvkit-indexer", max_reconnect_attempts=-1)
        self.js = self.nc.jetstream()
        tasks = [self.watch(self.cfg.names_kv, self.on_name)]
        await asyncio.sleep(2)   # camera names first, so the backfill stores them
        tasks += [self.consume(self.cfg.verified_stream, None, "verified"),
                  self.consume(self.cfg.detect_stream, "events.>", "detect"),
                  self.watch(self.cfg.review_kv, self.on_review, after_backfill=True), self.retention(), self.report()]
        log.info("indexing %s (events.>) and %s into the search index", self.cfg.detect_stream, self.cfg.verified_stream)
        await asyncio.gather(*tasks)


def main() -> None:
    ap = argparse.ArgumentParser(prog="cvkit-indexer", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", default="/etc/cvkit-verify/config.toml")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    index = searchlib.from_env()
    if index is None:
        raise SystemExit("CVKIT_SEARCH_URL isn't set: nothing to index into")
    asyncio.run(Indexer(load(a.config), index).run())


if __name__ == "__main__":
    main()
