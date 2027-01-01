"""A small local web page of recent detections, each with its snapshot.

    python -m cvkit_detect.view [--nats nats://127.0.0.1:4222] [--stream EDGE_DETECT] [--listen 127.0.0.1:8090]

It reads the box's own EDGE_DETECT stream (events.detect.> and their snapshots.> JPEGs) and serves:

    /              the page: the newest detections first, refreshed every 5 s
    /events.json   the same, as JSON
    /snap/<id>.jpg the snapshot of one event (the track's best frame once it has ended)

It listens on 127.0.0.1 unless told otherwise ($CVKIT_VIEW_LISTEN or --listen). There is no login, so only
open it to the network (0.0.0.0:8090) where everyone on that network may see the cameras' pictures.
Standard library plus nats-py only.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import html
import json
import logging
import os
import re
from collections import OrderedDict

log = logging.getLogger("cvkit_detect.view")

KEEP = 60                       # detections kept in memory and shown
SINCE_S = 24 * 3600             # replayed from the stream at start
SNAP_CACHE = 60                 # snapshots kept in memory
_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


class Recent:
    """The newest detections, one entry per event id (its start, updated by its end)."""

    def __init__(self, keep: int = KEEP):
        self.keep = keep
        self.events: OrderedDict[str, dict] = OrderedDict()

    def add(self, ev: dict) -> None:
        eid = ev.get("event_id")
        if not eid or not _ID.match(str(eid)):
            return
        cur = self.events.get(eid, {})
        if ev.get("kind") == "end":
            merged = {**cur, **{k: v for k, v in ev.items() if k in ("last_seen", "duration_s", "max_confidence",
                                                                      "snapshot", "label")}}
            merged.setdefault("ts", ev.get("first_seen") or ev.get("ts"))
            merged.setdefault("camera", ev.get("camera"))
            merged["ended"] = True
        else:
            merged = {**ev, **{k: cur[k] for k in ("ended", "duration_s", "last_seen") if k in cur}}
        self.events[eid] = merged
        self.events = OrderedDict(sorted(self.events.items(), key=lambda kv: kv[1].get("ts") or "", reverse=True)[
                                  : self.keep])

    def newest(self) -> list[dict]:
        return list(self.events.values())

    def snapshot_subject(self, eid: str) -> str | None:
        return (self.events.get(eid, {}).get("snapshot") or {}).get("subject")


def _when(ts: str) -> str:
    try:
        return dt.datetime.fromisoformat(ts).astimezone().strftime("%a %H:%M:%S %Z")
    except (TypeError, ValueError):
        return ""


def render(events: list[dict]) -> str:
    cards = []
    for e in events:
        eid = html.escape(e["event_id"])
        img = (f'<img src="/snap/{eid}.jpg" alt="{html.escape(str(e.get("label")))} on '
               f'{html.escape(str(e.get("camera")))}" loading="lazy">' if e.get("snapshot") else
               '<div class="noimg">no picture</div>')
        conf = e.get("max_confidence") or e.get("confidence") or 0
        dur = f' · {e["duration_s"]:.0f} s' if e.get("ended") and e.get("duration_s") else ""
        cards.append(f'<figure>{img}<figcaption><b>{html.escape(str(e.get("label")))}</b> {conf:.0%}'
                     f'<span>{html.escape(str(e.get("camera")))} · {_when(e.get("ts", ""))}{dur}</span>'
                     f'</figcaption></figure>')
    body = "\n".join(cards) or ('<p class="empty">No detections yet. They show here as they happen, with '
                                "the picture the detector saw.</p>")
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="5">
<title>cvkit · recent detections</title><style>
:root{{--bg:#fbfaf8;--card:#fff;--ink:#1a1d22;--muted:#626875;--line:#e6e3de;--accent:#c0612b;color-scheme:light}}
@media (prefers-color-scheme:dark){{:root{{--bg:#0f1114;--card:#161a1f;--ink:#e8eaee;--muted:#9aa1ad;--line:#262b33;
--accent:#ec8a50;color-scheme:dark}}}}
body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,sans-serif;padding:20px max(16px,3vw)}}
h1{{font-size:18px;margin:0 0 4px}} .sub{{color:var(--muted);margin:0 0 18px}}
main{{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:14px}}
figure{{margin:0;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}}
img,.noimg{{display:block;width:100%;aspect-ratio:16/9;object-fit:cover;background:#222}}
.noimg{{color:#999;display:flex;align-items:center;justify-content:center}}
figcaption{{padding:8px 10px}} figcaption b{{color:var(--accent);text-transform:capitalize}}
figcaption span{{display:block;color:var(--muted);font-size:13px}} .empty{{color:var(--muted)}}
</style></head><body><h1>cvkit · recent detections</h1>
<p class="sub">Newest first, from this machine only. Refreshes every 5 seconds.</p><main>
{body}
</main></body></html>"""


class View:
    def __init__(self, nats_url: str, stream: str):
        self.nats_url, self.stream = nats_url, stream
        self.recent = Recent()
        self.snaps: OrderedDict[str, bytes] = OrderedDict()
        self.js = None

    async def follow(self) -> None:
        import nats
        from nats.js.api import ConsumerConfig, DeliverPolicy
        while True:
            try:
                nc = await nats.connect(self.nats_url, name="cvkit-view", max_reconnect_attempts=-1)
                self.js = nc.jetstream()
                start = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=SINCE_S)).isoformat()
                sub = await self.js.subscribe("events.detect.>", stream=self.stream, ordered_consumer=True,
                                              config=ConsumerConfig(deliver_policy=DeliverPolicy.BY_START_TIME,
                                                                    opt_start_time=start))
                log.info("following %s on %s", self.stream, self.nats_url)
                async for msg in sub.messages:
                    try:
                        self.recent.add(json.loads(msg.data))
                    except ValueError:
                        pass
            except Exception as ex:  # noqa: BLE001  NATS not up yet, stream not made yet: retry
                log.info("waiting for %s (%s)", self.stream, ex)
                await asyncio.sleep(3)

    async def snapshot(self, eid: str) -> bytes | None:
        subj = self.recent.snapshot_subject(eid)
        if not subj or self.js is None:
            return None
        if self.recent.events.get(eid, {}).get("ended") and eid in self.snaps:
            return self.snaps[eid]
        try:
            m = await self.js.get_last_msg(self.stream, subj)
        except Exception:  # noqa: BLE001
            return self.snaps.get(eid)
        self.snaps[eid] = m.data
        while len(self.snaps) > SNAP_CACHE:
            self.snaps.popitem(last=False)
        return m.data

    async def route(self, path: str) -> tuple[int, str, bytes]:
        path = path.split("?", 1)[0]
        if path == "/":
            return 200, "text/html; charset=utf-8", render(self.recent.newest()).encode()
        if path == "/events.json":
            return 200, "application/json", json.dumps(self.recent.newest()).encode()
        m = re.match(r"^/snap/([^/]+)\.jpg$", path)
        if m and _ID.match(m.group(1)):
            jpg = await self.snapshot(m.group(1))
            if jpg:
                return 200, "image/jpeg", jpg
        return 404, "text/plain", b"not found\n"

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = (await asyncio.wait_for(reader.readline(), 10)).decode("latin-1")
            while (await asyncio.wait_for(reader.readline(), 10)) not in (b"\r\n", b"\n", b""):
                pass
            parts = line.split()
            if len(parts) < 2 or parts[0] not in ("GET", "HEAD"):
                status, ctype, body = 405, "text/plain", b"GET only\n"
            else:
                status, ctype, body = await self.route(parts[1])
            head = (f"HTTP/1.1 {status} {'OK' if status == 200 else 'Error'}\r\nContent-Type: {ctype}\r\n"
                    f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\n"
                    "Content-Security-Policy: default-src 'none'; img-src 'self'; style-src 'unsafe-inline'\r\n"
                    "Connection: close\r\n\r\n").encode()
            writer.write(head + (b"" if parts and parts[0] == "HEAD" else body))
            await writer.drain()
        except (asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            writer.close()


def parse_listen(s: str) -> tuple[str, int]:
    host, _, port = s.rpartition(":")
    return (host or "127.0.0.1").strip("[]"), int(port)


async def serve(nats_url: str, stream: str, listen: str) -> None:
    v = View(nats_url, stream)
    host, port = parse_listen(listen)
    server = await asyncio.start_server(v.handle, host, port)
    log.info("recent detections: http://%s:%d/", host, port)
    async with server:
        await asyncio.gather(server.serve_forever(), v.follow())


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(prog="cvkit-view", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--nats", default=os.environ.get("NATS_URL", "nats://127.0.0.1:4222"))
    ap.add_argument("--stream", default=os.environ.get("CVKIT_STREAM", "EDGE_DETECT"))
    ap.add_argument("--listen", default=os.environ.get("CVKIT_VIEW_LISTEN", "127.0.0.1:8090"))
    a = ap.parse_args(argv)
    asyncio.run(serve(a.nats, a.stream, a.listen))


if __name__ == "__main__":
    main()
