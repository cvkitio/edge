"""cvkit-console: review captured events, edit what to watch for, and keep an eye on storage.

A small web app next to cvkit-verify on nas01 (same image, its own Deployment), reached over the tailnet only
(``tailscale serve`` on nas01; see deploy/README in this component). Everything comes from NATS:

  Events    every Tier 1 start event and its Tier 2 verdict (hub stream VERIFIED: events.verified.>, alerts.>),
            replayed into memory at start and followed live. Snapshots come from the hub DETECT stream.
            Review marks (false alarm / correct, with a note) live in KV ``cvkit_console``.
  Rules     the alert rules in KV ``cvkit_verify.rules``; cvkit-verify reloads them within a minute.
  Storage   JetStream streams on the hub and on every edge box (through its JetStream domain over the leaf
            link), emd clip storage from each emd-agent's metrics, and free space on nas01's data disk.
            Over ``warn_pct`` of a limit, it alerts the configured sinks (once a day per item).
  Health    leaf links to the hub, and when each camera last produced an event.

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
from dataclasses import dataclass, field
from importlib import resources

import aiohttp
import nats
from aiohttp import web
from nats.js.api import ConsumerConfig, DeliverPolicy

from .alerts import Alerter, dump_rules, parse_rules

log = logging.getLogger("cvkit_console")


@dataclass
class Edge:
    name: str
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


def load(path: str) -> ConsoleConfig:
    d = tomllib.load(open(path, "rb")) if path and os.path.exists(path) else {}
    c = dict(d.get("console", {}))
    edges = [Edge(**e) for e in c.pop("edge", [])]
    cfg = ConsoleConfig(**{k: v for k, v in c.items() if k in ConsoleConfig.__dataclass_fields__})
    cfg.nats_url = c.get("nats_url", d.get("nats_url", cfg.nats_url))
    cfg.tz = c.get("tz", d.get("tz", cfg.tz))
    cfg.edges = edges
    cfg.config_rules = list(d.get("alert", []))
    return cfg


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

    def add(self, subject: str, doc: dict) -> None:
        eid = doc.get("event_id")
        if not eid:
            return
        if subject.startswith("alerts."):
            self.alerts[eid] = doc
            return
        if eid not in self.events:
            self.order.append(eid)
        self.events[eid] = doc
        if len(self.order) > self.cap:
            for old in self.order[: len(self.order) - self.cap]:
                self.events.pop(old, None)
                self.alerts.pop(old, None)
            del self.order[: len(self.order) - self.cap]

    def query(self, *, camera: str = "", label: str = "", status: str = "", review: str = "",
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
            if camera and d.get("camera") != camera:
                continue
            lab = (d.get("verdict") or {}).get("label") or (d.get("claim") or {}).get("label", "")
            if label and label not in (lab, (d.get("claim") or {}).get("label")):
                continue
            st = ("alert" if eid in self.alerts else
                  "real" if d.get("real") is True else "rejected" if d.get("real") is False else "unverified")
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


class Console:
    def __init__(self, cfg: ConsoleConfig):
        self.cfg = cfg
        self.index = Index(cfg.max_events)
        self.reviews: dict[str, dict] = {}
        self.storage: dict = {"items": [], "checked": None}
        self.alerter = Alerter([], cfg.tz)
        self.warned: dict[str, str] = {}   # item -> date last warned
        self.http: aiohttp.ClientSession | None = None

    # -- NATS ----------------------------------------------------------------
    async def connect(self) -> None:
        self.nc = await nats.connect(self.cfg.nats_url, name="cvkit-console", max_reconnect_attempts=-1)
        self.js = self.nc.jetstream()
        try:
            self.kv = await self.js.key_value(self.cfg.kv_bucket)
        except Exception:  # noqa: BLE001
            self.kv = await self.js.create_key_value(bucket=self.cfg.kv_bucket, history=5,
                                                     description="cvkit-console review marks")
        self.vkv = await self.js.key_value(self.cfg.verify_kv)
        await self.load_reviews()
        for subj in ("events.verified.>", "alerts.>"):
            await self.js.subscribe(subj, stream=self.cfg.verified_stream, ordered_consumer=True,
                                    cb=self._on_msg, config=ConsumerConfig(deliver_policy=DeliverPolicy.ALL))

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
        d = self.index.events.get(eid)
        subj = ((d or {}).get("snapshot") or {}).get("subject")
        if not subj:
            return None
        try:
            return (await self.js.get_last_msg(self.cfg.detect_stream, subj, direct=True)).data
        except Exception:  # noqa: BLE001  aged out of DETECT
            return None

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
        items: list[dict] = await self.stream_items(self.js, "nas01 hub", None)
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
        leafs, cams = [], []
        try:
            async with self.http.get(f"{self.cfg.nats_monitor}/leafz", timeout=aiohttp.ClientTimeout(total=5)) as r:
                for lf in (await r.json()).get("leafs", []):
                    leafs.append({"name": lf.get("name"), "ip": lf.get("ip"), "rtt": lf.get("rtt"),
                                  "in_msgs": lf.get("in_msgs"), "in_bytes": lf.get("in_bytes")})
        except Exception as ex:  # noqa: BLE001
            leafs.append({"error": type(ex).__name__})
        try:
            si = await self.js.stream_info(self.cfg.detect_stream, subjects_filter="events.detect.>")
            subjects = sorted((si.state.subjects or {}).items())
        except Exception:  # noqa: BLE001
            subjects = []
        for subj, n in subjects:
            _, _, site, cam = subj.split(".", 3)
            last = None
            try:
                m = await self.js.get_last_msg(self.cfg.detect_stream, subj, direct=True)
                last = json.loads(m.data).get("ts")
            except Exception:  # noqa: BLE001
                pass
            cams.append({"site": site, "camera": cam, "events": n, "last": last})
        agents = []
        for e in self.cfg.edges:
            if not e.metrics:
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

        @r.get("/api/events")
        async def events(req):
            q = req.query
            rows, more = self.index.query(camera=q.get("camera", ""), label=q.get("label", ""),
                                          status=q.get("status", ""), review=q.get("review", ""),
                                          since=q.get("since", ""), until=q.get("until", ""),
                                          before=q.get("before", ""), limit=min(500, int(q.get("limit", 100))),
                                          reviews=self.reviews)
            return web.json_response({"events": rows, "more": more, "total": len(self.index.order)})

        @r.get("/api/facets")
        async def facets(_):
            cams = sorted({d.get("camera", "") for d in self.index.events.values()})
            return web.json_response({"cameras": cams, "tz": self.cfg.tz})

        @r.get("/api/snapshot/{eid}")
        async def snap(req):
            jpeg = await self.snapshot(req.match_info["eid"])
            if jpeg is None:
                raise web.HTTPNotFound(text="snapshot no longer kept")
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
            try:   # optimistic: refuse if someone else saved since this page loaded
                rev = await self.vkv.update("rules", dump_rules(rules), last=int(body.get("revision") or 0))
            except Exception:  # noqa: BLE001
                raise web.HTTPConflict(text="the rules changed since you loaded them; reload and try again") from None
            log.info("rules saved (revision %s): %s", rev, ", ".join(r.name for r in rules))
            return web.json_response({"rules": json.loads(dump_rules(rules)), "revision": rev})

        @r.get("/api/storage")
        async def storage(req):
            if req.query.get("refresh") or not self.storage["checked"]:
                await self.check_storage()
            return web.json_response({**self.storage, "warn_pct": self.cfg.warn_pct})

        @r.get("/api/health")
        async def health(_):
            return web.json_response(await self.health())

        @r.get("/healthz")
        async def healthz(_):
            return web.Response(text="ok" if self.nc.is_connected else "nats down",
                                status=200 if self.nc.is_connected else 503)

        app = web.Application(client_max_size=1 << 20)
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
