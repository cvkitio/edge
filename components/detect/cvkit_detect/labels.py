"""Which object classes count as detections, per site and per camera, changed live from NATS KV.

    KV bucket cvkit_labels, on this box's own NATS (its JetStream domain):
      <site>            {"labels": ["person", "car", ...], "min_confidence": 0.5}   every camera of the site
      <site>.<camera>   {"labels": ["person"]}                                       one camera (wins over the site)

A camera uses its own entry, else its site's, else detect.toml's [events] labels and min_confidence. A missing
``min_confidence`` in an entry means the next level's. Changes apply within a second of the write, with no
restart, to tracks that start after it.

Where the bucket lives: on the edge box, not the hub. The detector reads it from its local server, so a leaf link
that is down changes nothing at the site (it keeps the last lists, and a restart reads them from local disk).
cvkit-console writes it from the hub through the site's JetStream domain ($JS.<domain>.API, over the leaf link);
while the link is down the console says so instead of saving. A detector on the hub's own NATS (the hub site, or
option a in docs/deployment/adding-a-site.md) uses the hub's bucket.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging

log = logging.getLogger(__name__)

BUCKET = "cvkit_labels"


def key(site: str, camera: str = "") -> str:
    return f"{site}.{camera}" if camera else site


def parse(value: bytes | str | None) -> dict | None:
    """A KV entry as {"labels": frozenset, "min_confidence": float | None}, or None if it isn't a valid one."""
    if not value:
        return None
    try:
        d = json.loads(value)
        labels = d.get("labels")
        if not isinstance(labels, list) or not labels or not all(isinstance(x, str) and x for x in labels):
            return None
        mc = d.get("min_confidence")
        if mc is not None:
            mc = float(mc)
            if not 0.0 <= mc <= 1.0:
                return None
        return {"labels": frozenset(labels), "min_confidence": mc}
    except (ValueError, TypeError, AttributeError):
        return None


def effective(default_labels: frozenset[str], default_conf: float, entries: dict[str, dict], site: str,
              camera: str) -> tuple[frozenset[str], float, str]:
    """(labels, min_confidence, where the labels came from: "camera" | "site" | "config") for one camera."""
    cam, st = entries.get(key(site, camera)), entries.get(key(site))
    conf = default_conf
    if st and st["min_confidence"] is not None:
        conf = st["min_confidence"]
    if cam and cam["min_confidence"] is not None:
        conf = cam["min_confidence"]
    if cam:
        return cam["labels"], conf, "camera"
    if st:
        return st["labels"], conf, "site"
    return default_labels, conf, "config"


class LabelWatcher:
    """Keeps each camera's EventTracker policy in step with the bucket."""

    def __init__(self, default_labels: frozenset[str], default_conf: float, cams: list):
        self.default_labels, self.default_conf = frozenset(default_labels), default_conf
        self.cams = cams                  # objects with .cam.site, .cam.name, .tracker (and get .labels_from)
        self.entries: dict[str, dict] = {}
        for c in cams:
            c.labels_from = "config"

    def set(self, k: str, value) -> None:
        e = parse(value)
        if e is None:
            if value:
                log.warning("labels: ignoring %s: not {\"labels\": [...], \"min_confidence\": 0..1}", k)
            self.entries.pop(k, None)
        else:
            self.entries[k] = e
        self.apply()

    def apply(self) -> None:
        for c in self.cams:
            labels, conf, src = effective(self.default_labels, self.default_conf, self.entries, c.cam.site, c.cam.name)
            p = c.tracker.policy
            if p.labels != labels or p.min_confidence != conf:
                # one reference swap: update() reads self.policy once per frame, so a frame sees old or new
                c.tracker.policy = dataclasses.replace(p, labels=labels, min_confidence=conf)
                log.info("labels: %s/%s now %s (min %.2f, from %s)", c.cam.site, c.cam.name,
                         ",".join(sorted(labels)), conf, src)
            c.labels_from = src

    async def bucket(self, js):
        try:
            return await js.key_value(BUCKET)
        except Exception:  # noqa: BLE001  first run on this server
            return await js.create_key_value(bucket=BUCKET, history=5,
                                             description="cvkit-detect labels per site and camera (cvkit-console)")

    async def run(self, js) -> None:
        """Watch the bucket for ever; on any error (server restart) start again from its current contents."""
        while True:
            try:
                kv = await self.bucket(js)
                w = await kv.watchall()
                seen: dict[str, object] = {}
                initial = True
                async for e in w:
                    if e is None:            # the end of the current contents
                        if initial:
                            for k in list(self.entries):
                                if k not in seen:
                                    self.entries.pop(k)
                            self.apply()
                            initial = False
                        continue
                    val = None if e.operation in ("DEL", "PURGE") else e.value
                    seen[e.key] = val
                    self.set(e.key, val)
            except asyncio.CancelledError:
                raise
            except Exception as ex:  # noqa: BLE001
                log.warning("labels: watching %s: %s; retrying in 10 s", BUCKET, type(ex).__name__)
            await asyncio.sleep(10)
