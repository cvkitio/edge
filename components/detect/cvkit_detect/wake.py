"""Battery cameras that sleep: when to wake them, and their own motion alerts over MQTT.

A battery camera (Reolink Argus and the like) has no TCP services while it sleeps. A bridge running as
a separate container (Neolink, AGPL-3.0, not part of cvkit: see INSTALL.md, "Battery and solar
cameras") speaks the camera's wake protocol and serves its stream as plain RTSP. Opening that RTSP
stream wakes the camera; closing it lets the camera sleep again. cvkit only talks RTSP and MQTT to the
bridge, so no bridge code is linked into or shipped with cvkit.

For a camera with ``mode = "wake"`` cvkit-detect does not keep the stream open. ``WakeScheduler``
decides when to open it:

* every ``wake_every`` seconds (the schedule),
* when the camera reports its own motion (``wake_on_motion``: the bridge's MQTT motion topic),
* when someone asks (the console's "Wake now", ``edge.wake.<site>.<camera>``),

and keeps it open for ``wake_seconds`` from the first frame. Never two wakes at once, never sooner
than ``wake_min_gap`` after the last one ended, and after a failed wake (camera out of range, flat
battery, bridge down) the schedule backs off: the interval doubles per failure, up to an hour, so
an unreachable camera is not asked again and again.

``MQTTSubscriber`` is a minimal MQTT 3.1.1 subscriber (QoS 0, no TLS) written here so cvkit needs no
MQTT library: it connects, subscribes, calls back on PUBLISH and pings to keep the session alive.
Nothing in this module imports GStreamer, so it is tested on its own (tests/test_wake.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import struct
import time
import urllib.parse
from dataclasses import dataclass
from typing import Callable

log = logging.getLogger(__name__)

ASLEEP, WAKING, AWAKE = "asleep", "waking", "awake"
UNREACHABLE = "unreachable"   # asleep, and the last UNREACHABLE_AFTER wakes failed
UNREACHABLE_AFTER = 3
MAX_BACKOFF_S = 3600.0


class WakeScheduler:
    """When to wake one battery camera. Pure logic with an injectable clock (wall time, seconds)."""

    def __init__(self, every: float, seconds: float, on_motion: bool = True, min_gap: float = 30.0,
                 timeout: float = 20.0, clock: Callable[[], float] = time.time):
        self.every, self.seconds, self.on_motion = float(every), float(seconds), on_motion
        self.min_gap, self.timeout, self.clock = float(min_gap), float(timeout), clock
        now = clock()
        self.state = ASLEEP
        self.next_wake = now + min(self.every, 15.0)   # first look soon after start, then on the schedule
        self.pending = ""            # "motion" | "request": a wake asked for outside the schedule
        self.started = 0.0           # this wake began (stream opened)
        self.awake_at = 0.0          # first frame of this wake
        self.reason = ""
        self.last_wake = 0.0         # start of the last wake that delivered frames
        self.last_end = -1e18        # end of the last wake, good or bad
        self.last_reason = ""
        self.last_error = ""
        self.failures = 0            # wakes in a row that delivered no frames
        self.wakes = 0
        self.motion_events = 0

    # -- triggers -------------------------------------------------------------
    def motion(self) -> bool:
        """The camera reported motion (its own PIR). True if that will wake it."""
        self.motion_events += 1
        if not self.on_motion or self.active:
            return False   # already awake: the frames are on their way
        self.pending = self.pending or "motion"
        return True

    def request(self) -> bool:
        """Someone asked to see the camera now (console). Honours wake_min_gap like motion does."""
        if self.active:
            return False
        self.pending = "request"
        return True

    # -- the loop asks --------------------------------------------------------
    @property
    def active(self) -> bool:
        return self.state in (WAKING, AWAKE)

    def due(self, now: float | None = None) -> str:
        """Why the camera should wake now ("schedule", "motion", "request"), or "" if it should not."""
        now = self.clock() if now is None else now
        if self.active:
            return ""                                  # never two wakes at once
        if self.pending and now >= self.last_end + self.min_gap:
            return self.pending
        if now >= self.next_wake:
            return "schedule"
        return ""

    def seconds_until_due(self, now: float | None = None) -> float:
        now = self.clock() if now is None else now
        if self.active:
            return 1.0
        t = self.next_wake
        if self.pending:
            t = min(t, self.last_end + self.min_gap)
        return max(0.0, t - now)

    def start(self, reason: str, now: float | None = None) -> bool:
        now = self.clock() if now is None else now
        if self.active:
            return False
        self.state, self.reason, self.started, self.awake_at = WAKING, reason, now, 0.0
        if reason == self.pending:
            self.pending = ""
        return True

    def first_frame(self, now: float | None = None) -> None:
        now = self.clock() if now is None else now
        if self.state == WAKING:
            self.state, self.awake_at = AWAKE, now

    def window_over(self, now: float | None = None) -> bool:
        """Close the stream now? After wake_seconds of frames, or wake_timeout with none."""
        now = self.clock() if now is None else now
        if self.state == AWAKE:
            return now >= self.awake_at + self.seconds
        if self.state == WAKING:
            return now >= self.started + self.timeout
        return True

    def finish(self, error: str = "", now: float | None = None) -> None:
        """The stream is closed. A wake that delivered no frames counts as a failure."""
        now = self.clock() if now is None else now
        ok = self.state == AWAKE and not error
        if self.state == WAKING and not error:
            error = f"no picture within {self.timeout:.0f} s (camera asleep out of range, battery flat, or bridge down)"
        self.last_end, self.last_reason = now, self.reason
        if self.state == AWAKE:
            self.last_wake = self.started     # frames arrived, even if the stream then errored
            self.wakes += 1
        if ok:
            self.failures, self.last_error = 0, ""
            self.next_wake = now + self.every
        else:
            self.failures += 1
            self.last_error = error
            self.next_wake = now + self.backoff()
        self.state = UNREACHABLE if self.failures >= UNREACHABLE_AFTER else ASLEEP

    def backoff(self) -> float:
        """Seconds to the next scheduled try after `failures` failed wakes in a row."""
        if self.failures <= 0:
            return self.every
        return min(self.every * 2 ** (self.failures - 1), max(self.every, MAX_BACKOFF_S))

    def status(self) -> dict:
        """For the edge.status heartbeat (wall-clock times, seconds since the epoch)."""
        return {"state": self.state, "every_s": self.every, "seconds": self.seconds, "on_motion": self.on_motion,
                "last_wake": round(self.last_wake, 3) or None, "last_reason": self.last_reason or None,
                "next_wake": None if self.active else round(self.next_wake, 3),
                "pending": self.pending or None, "wakes": self.wakes, "failures": self.failures,
                "motion_events": self.motion_events}


# -- MQTT -------------------------------------------------------------------------

@dataclass
class MQTTConfig:
    url: str = "mqtt://127.0.0.1:1883"   # the broker the bridge publishes to (mqtt://user:pass@host:port)
    username: str = ""                   # or in the URL; ${VAR} is expanded from the environment
    password: str = ""
    client_id: str = ""                  # default: cvkit-detect-<edge>
    keepalive_s: int = 30

    def __post_init__(self):
        u = urllib.parse.urlsplit(self.url)
        if u.scheme not in ("mqtt", "tcp"):
            raise ValueError(f"[mqtt] url must be mqtt://host:port (no TLS yet), not {self.url!r}")


def _str(s: str) -> bytes:
    b = s.encode()
    return struct.pack("!H", len(b)) + b


def _remaining(n: int) -> bytes:
    out = bytearray()
    while True:
        byte, n = n % 128, n // 128
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def connect_packet(client_id: str, username: str = "", password: str = "", keepalive: int = 30) -> bytes:
    flags = 0x02 | (0x80 if username else 0) | (0x40 if username and password else 0)   # clean session
    body = _str("MQTT") + bytes([4, flags]) + struct.pack("!H", keepalive) + _str(client_id)
    if username:
        body += _str(username)
        if password:
            body += _str(password)
    return bytes([0x10]) + _remaining(len(body)) + body


def subscribe_packet(packet_id: int, topics: list[str]) -> bytes:
    body = struct.pack("!H", packet_id) + b"".join(_str(t) + b"\x00" for t in topics)
    return bytes([0x82]) + _remaining(len(body)) + body


def topic_matches(pattern: str, topic: str) -> bool:
    p, t = pattern.split("/"), topic.split("/")
    for i, part in enumerate(p):
        if part == "#":
            return True
        if i >= len(t) or part not in ("+", t[i]):
            return False
    return len(p) == len(t)


async def _read_packet(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    head = (await reader.readexactly(1))[0]
    n, mult = 0, 1
    for _ in range(4):
        b = (await reader.readexactly(1))[0]
        n += (b & 0x7F) * mult
        mult *= 128
        if not b & 0x80:
            break
    return head, await reader.readexactly(n) if n else b""


class MQTTSubscriber:
    """Subscribe to topics and call on_message(topic, payload). Reconnects with backoff until stopped."""

    def __init__(self, cfg: MQTTConfig, topics: list[str], on_message: Callable[[str, bytes], None],
                 client_id: str = "cvkit-detect"):
        self.cfg, self.topics, self.on_message = cfg, sorted(set(topics)), on_message
        u = urllib.parse.urlsplit(cfg.url)
        self.host, self.port = u.hostname or "127.0.0.1", u.port or 1883
        self.username = cfg.username or urllib.parse.unquote(u.username or "")
        self.password = cfg.password or urllib.parse.unquote(u.password or "")
        self.client_id = cfg.client_id or client_id
        self.connected = False
        self.last_error = ""

    async def run(self) -> None:
        backoff = 1.0
        while True:
            try:
                await self._session()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as ex:  # noqa: BLE001  broker down, refused, connection dropped
                self.last_error = str(ex) or type(ex).__name__
                log.warning("mqtt %s:%d: %s; retrying in %.0fs", self.host, self.port, self.last_error, backoff)
            self.connected = False
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)

    async def _session(self) -> None:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), 10)
        try:
            writer.write(connect_packet(self.client_id, self.username, self.password, self.cfg.keepalive_s))
            await writer.drain()
            head, body = await asyncio.wait_for(_read_packet(reader), 10)
            if head >> 4 != 2 or len(body) < 2 or body[1] != 0:
                raise ConnectionError(f"broker refused the connection (CONNACK code {body[1] if len(body) > 1 else '?'})")
            writer.write(subscribe_packet(1, self.topics))
            await writer.drain()
            self.connected, self.last_error = True, ""
            log.info("mqtt: connected to %s:%d, subscribed to %s", self.host, self.port, ", ".join(self.topics))
            ka = max(5, self.cfg.keepalive_s)
            while True:
                try:
                    head, body = await asyncio.wait_for(_read_packet(reader), ka / 2)
                except asyncio.TimeoutError:
                    writer.write(b"\xc0\x00")    # PINGREQ
                    await writer.drain()
                    continue
                if head >> 4 == 3:               # PUBLISH (we subscribe at QoS 0, so no packet id)
                    qos = (head >> 1) & 3
                    tlen = struct.unpack("!H", body[:2])[0]
                    topic = body[2:2 + tlen].decode(errors="replace")
                    payload = body[2 + tlen + (2 if qos else 0):]
                    if qos == 1:                 # a broker may still send QoS 1: acknowledge it
                        writer.write(b"\x40\x02" + body[2 + tlen:4 + tlen])
                    if head & 0x01:
                        # retained: an old state replayed on (re)connect, not a new alert. Neolink publishes
                        # status/motion with retain, so acting on it would wake the camera at every start
                        # and every broker reconnect (and a stale "on" stays retained after a disconnect).
                        log.debug("mqtt: ignoring retained %s", topic)
                        continue
                    try:
                        self.on_message(topic, payload)
                    except Exception:  # noqa: BLE001
                        log.exception("mqtt: handler for %s failed", topic)
        finally:
            writer.close()


MOTION_ON = {"on", "true", "1", "motion", "yes"}


def is_motion(payload: bytes) -> bool:
    """Neolink publishes "on" / "off" on neolink/<camera>/status/motion; accept the common spellings, and JSON
    such as a Zigbee2MQTT PIR sensor's {"occupancy": true} or {"motion": "ON"}."""
    text = payload.strip().decode(errors="replace")
    if text.startswith("{"):
        try:
            doc = json.loads(text)
        except ValueError:
            return False
        return any(str(doc[k]).lower() in MOTION_ON for k in ("occupancy", "motion", "state") if k in doc)
    return text.lower() in MOTION_ON
