"""Notification settings per app device: what the sender lets through (fcm.wants), the console routes that store
them with the device (KV cvkit_push), and that the alert sender skips devices that don't want an alert."""

from __future__ import annotations

import asyncio
import datetime as dt
import json

import pytest

from cvkit_verify import alerts, fcm

ALERT = {"schema": "cvkit.alert.v1", "rule": "delivery van", "site": "site-a", "cameras": ["gate"],
         "camera_names": ["Front gate"], "label": "vehicle", "status": "verified", "event_id": "e1"}
# 2026-12-10 12:00 UTC
NOON = dt.datetime(2026, 12, 10, 12, 0, tzinfo=dt.timezone.utc).timestamp()


def prefs(**kw):
    return fcm.parse_prefs(kw)


def test_no_prefs_means_every_alert():
    assert fcm.wants(None, ALERT) and fcm.wants({}, ALERT)
    assert fcm.wants(prefs(), ALERT, NOON), "the defaults let everything through"


@pytest.mark.parametrize("kw, ok", [
    ({"sites": ["site-a"]}, True), ({"sites": ["site-b"]}, False),
    ({"cameras": ["site-a/gate"]}, True), ({"cameras": ["site-a/yard"]}, False),
    ({"cameras": ["site-b/gate"]}, False),                       # same camera name, another site
    ({"kinds": ["vehicle", "person"]}, True), ({"kinds": ["person"]}, False),
    ({"rules": ["delivery van"]}, True), ({"rules": ["person after hours"]}, False),
    ({"confirmed_only": True}, True),
])
def test_filters(kw, ok):
    assert fcm.wants(prefs(**kw), ALERT, NOON) is ok


def test_confirmed_only_drops_edge_only_and_unverified():
    p = prefs(confirmed_only=True)
    assert not fcm.wants(p, {**ALERT, "status": "hailo"}, NOON)
    assert not fcm.wants(p, {**ALERT, "status": "unverified"}, NOON)
    assert fcm.wants(prefs(), {**ALERT, "status": "hailo"}, NOON), "edge-only alerts come by default"


def test_quiet_hours_in_the_device_time_zone_and_wrapping_midnight():
    # noon UTC is 23:00 in Hobart (UTC+11 in December) and 07:00 in New York
    hobart = prefs(quiet={"start": "22:00", "end": "07:00", "tz": "Australia/Hobart"})
    assert not fcm.wants(hobart, ALERT, NOON)
    ny = prefs(quiet={"start": "22:00", "end": "07:00", "tz": "America/New_York"})
    assert fcm.wants(ny, ALERT, NOON), "07:00 is the end of the window, not in it"
    day = prefs(quiet={"start": "11:00", "end": "13:00", "tz": "UTC"})
    assert not fcm.wants(day, ALERT, NOON)


def test_mute_until():
    assert not fcm.wants(prefs(mute_until=NOON + 3600), ALERT, NOON)
    assert fcm.wants(prefs(mute_until=NOON - 1), ALERT, NOON)


@pytest.mark.parametrize("bad", [
    {"kinds": ["dragon"]}, {"cameras": ["no-slash"]}, {"sites": "site-a"}, {"rules": [""]},
    {"quiet": {"start": "25:00", "end": "07:00"}}, {"quiet": {"start": "22:00", "end": "07:00", "tz": "Mars/Base"}},
    {"mute_until": "soon"}, {"mute_until": True}, [],
])
def test_bad_prefs_are_refused(bad):
    with pytest.raises(ValueError):
        fcm.parse_prefs(bad)


def test_why_line():
    assert fcm.why(ALERT) == "rule: delivery van · Front gate"
    assert fcm.why({"cameras": ["gate"]}) == "gate"


class FakeFCM:
    def __init__(self):
        self.sent = []

    def send(self, token, title, body, data=None, link=""):
        self.sent.append((token, body, data))
        return True, ""


def test_sender_skips_devices_that_dont_want_it(monkeypatch):
    for k in ("TELEGRAM_BOT_TOKEN", "ALERT_WEBHOOK_URL", "NTFY_URL", "APP_URL"):
        monkeypatch.delenv(k, raising=False)
    a = alerts.Alerter([])
    a.fcm = FakeFCM()
    a.devices = {"old": {"token": "t-old"},                                       # older app: no prefs
                 "people": {"token": "t-people", "prefs": prefs(kinds=["person"])},
                 "vans": {"token": "t-vans", "prefs": prefs(rules=["delivery van"])},
                 "muted": {"token": "t-muted", "prefs": prefs(mute_until=4e9)}}
    assert a.push("delivery van: white van, Front gate", "12:00:00 a white van", None, ALERT) == ["app"]
    assert sorted(t for t, _, _ in a.fcm.sent) == ["t-old", "t-vans"]
    _, body, data = a.fcm.sent[0]
    assert body.endswith("\nrule: delivery van · Front gate") and data["why"] == "rule: delivery van · Front gate"


# ---- console routes ------------------------------------------------------------------------------------------
class FakeEntry:
    def __init__(self, value):
        self.value = value


class FakeKV:
    def __init__(self):
        self.data = {}

    async def get(self, k):
        if k not in self.data:
            raise KeyError(k)
        return FakeEntry(self.data[k])

    async def put(self, k, v):
        self.data[k] = v
        return len(self.data)

    async def delete(self, k):
        self.data.pop(k, None)

    async def keys(self):
        if not self.data:
            raise RuntimeError("no keys")
        return list(self.data)


def console_go(fn, role="owner"):
    from aiohttp.test_utils import TestClient, TestServer
    from cvkit_verify.console import Console, ConsoleConfig

    c = Console(ConsoleConfig(nats_monitor="", role=role))

    class NC:
        is_connected = True
    c.nc, c.js, c.push_kv = NC(), None, FakeKV()

    async def run():
        async with TestClient(TestServer(c.app())) as cl:
            return await fn(cl, c)
    return asyncio.run(run())


TOKEN = "fcm-installation-id-" + "x" * 20
KEY = fcm.device_key(TOKEN)


def test_console_stores_prefs_with_the_device_and_keeps_them_on_re_register():
    async def fn(cl, c):
        r = await cl.post("/api/devices", json={"token": TOKEN, "platform": "android", "name": "phone"})
        assert r.status == 200 and "prefs" not in json.loads(c.push_kv.data[KEY])     # older apps: no prefs
        r = await cl.put(f"/api/devices/{KEY}/prefs", json={"kinds": ["person"], "quiet": {"start": "22:00", "end": "07:00",
                                                                                         "tz": "Australia/Hobart"}})
        assert r.status == 200
        got = await (await cl.get(f"/api/devices/{KEY}")).json()
        assert got["prefs"]["kinds"] == ["person"] and got["prefs"]["quiet"]["tz"] == "Australia/Hobart"
        assert "token" not in got, "the token never leaves the console"
        await cl.post("/api/devices", json={"token": TOKEN, "platform": "android", "name": "phone"})   # app start
        assert json.loads(c.push_kv.data[KEY])["prefs"]["kinds"] == ["person"]
        r = await cl.put(f"/api/devices/{KEY}/prefs", json={"kinds": ["dragon"]})
        assert r.status == 400
        r = await cl.put(f"/api/devices/{KEY}/prefs", data="null", headers={"Content-Type": "application/json"})
        assert r.status == 200 and "prefs" not in json.loads(c.push_kv.data[KEY])
        assert (await cl.get(f"/api/devices/{'0' * 40}")).status == 404
        assert (await cl.put(f"/api/devices/{'0' * 40}/prefs", json={})).status == 404
        r = await cl.post("/api/devices", json={"token": TOKEN, "prefs": {"rules": ["delivery van"]}})
        assert json.loads(c.push_kv.data[KEY])["prefs"]["rules"] == ["delivery van"]
    console_go(fn)


def test_viewer_console_refuses_device_settings():
    async def fn(cl, c):
        assert (await cl.get(f"/api/devices/{KEY}")).status == 403
        assert (await cl.put(f"/api/devices/{KEY}/prefs", json={})).status == 403
    console_go(fn, role="viewer")
