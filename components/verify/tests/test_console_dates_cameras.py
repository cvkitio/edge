"""Console API: filtering events by date (local days in the console's time zone) and removing / restoring cameras.

No NATS: the console runs on aiohttp's test server with in-memory KV fakes.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import time

import pytest

from cvkit_verify import auth as auth_
from cvkit_verify.console import Console, ConsoleConfig, Index, day_range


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
        return 1

    async def delete(self, k):
        self.data.pop(k, None)

    async def keys(self):
        if not self.data:
            raise RuntimeError("no keys")
        return list(self.data)


def ev(eid, ts, site="s1", camera="cam1"):
    return {"event_id": eid, "site": site, "camera": camera, "ts": ts, "real": True, "status": "verified",
            "claim": {"label": "person"}, "verdict": {"real": True, "label": "person"}}


# ---- date filtering --------------------------------------------------------------------------------------------

def test_day_range_uses_the_console_time_zone():
    # Hobart in December is UTC+11 (daylight time): 17 Dec local starts at 16 Dec 13:00 UTC
    a, b = day_range("2026-12-17", "2026-12-17", "Australia/Hobart")
    assert dt.datetime.fromtimestamp(a, dt.timezone.utc) == dt.datetime(2026, 12, 16, 13, 0, tzinfo=dt.timezone.utc)
    assert dt.datetime.fromtimestamp(b + 1e-6, dt.timezone.utc) == dt.datetime(2026, 12, 17, 13, 0, tzinfo=dt.timezone.utc)
    a, b = day_range("2026-07-01", "", "Australia/Hobart")      # winter: UTC+10
    assert dt.datetime.fromtimestamp(a, dt.timezone.utc) == dt.datetime(2026, 6, 30, 14, 0, tzinfo=dt.timezone.utc)
    assert b is None
    assert day_range("", "", "UTC") == (None, None)


def test_day_range_across_a_daylight_saving_change_is_whole_days():
    # Clocks go forward on 4 Oct 2026 in Hobart: that local day is 23 hours long
    a, b = day_range("2026-10-04", "2026-10-04", "Australia/Hobart")
    assert round(b + 1e-6 - a) == 23 * 3600
    a, b = day_range("2026-04-05", "2026-04-05", "Australia/Hobart")   # clocks go back: 25 hours
    assert round(b + 1e-6 - a) == 25 * 3600


@pytest.mark.parametrize("f,t", [("2026-13-01", ""), ("17/12/2026", ""), ("", "yesterday"), ("2026-12-10", "2026-12-01")])
def test_day_range_refuses_bad_dates(f, t):
    with pytest.raises(ValueError):
        day_range(f, t, "UTC")


def test_query_compares_instants_not_strings():
    """Timestamps in "Z", "+00:00" and other offsets, with and without fractions, compare as times."""
    ix = Index(100)
    ix.add("events.verified.s1.cam1", ev("z", "2026-12-16T12:59:59.900Z"))                 # 23:59:59.9 Hobart, 16th
    ix.add("events.verified.s1.cam1", ev("a", "2026-12-16T13:00:00+00:00"))                # midnight Hobart, 17th
    ix.add("events.verified.s1.cam1", ev("b", "2026-12-17T00:00:00.123+11:00"))            # same instant + 0.123 s
    ix.add("events.verified.s1.cam1", ev("c", "2026-12-17T12:59:59.999+00:00"))            # last ms of the 17th
    ix.add("events.verified.s1.cam1", ev("d", "2026-12-17T13:00:00.000Z"))                 # 18th
    ix.add("events.verified.s1.cam1", ev("bad", "not a time"))
    a, b = day_range("2026-12-17", "2026-12-17", "Australia/Hobart")
    rows, _ = ix.query(since=a, until=b)
    assert [r["event_id"] for r in rows] == ["c", "b", "a"]
    rows, _ = ix.query(since="2026-12-17T00:00:00+11:00", until="2026-12-17T13:00:00Z")    # ISO bounds work too
    assert [r["event_id"] for r in rows] == ["d", "c", "b", "a"]
    assert len(ix.query()[0]) == 6                                                         # no range: every event


def make(role="owner", tz="Australia/Hobart", **cfg):
    c = Console(ConsoleConfig(nats_monitor="", role=role, tz=tz, **cfg))

    class NC:
        is_connected = True
    c.nc, c.js = NC(), None
    c.names_kv, c.removed_kv = FakeKV(), FakeKV()
    return c


def call(c, fn, headers=None):
    from aiohttp.test_utils import TestClient, TestServer

    async def run():
        async with TestClient(TestServer(c.app())) as cl:
            return await fn(cl)
    return asyncio.run(run())


def test_events_api_date_filter_and_pagination():
    c = make()
    # Five events an hour apart around local midnight on 17 Dec (Hobart, UTC+11), oldest first
    base = dt.datetime(2026, 12, 16, 11, 0, tzinfo=dt.timezone.utc)          # 22:00 local on the 16th
    for i in range(5):
        c.index.add("events.verified.s1.cam1", ev(f"e{i}", (base + dt.timedelta(hours=i)).isoformat()))

    async def fn(cl):
        ids = lambda d: [e["event_id"] for e in d["events"]]   # noqa: E731
        d = await (await cl.get("/api/events?date_from=2026-12-17&date_to=2026-12-17")).json()
        assert ids(d) == ["e4", "e3", "e2"]                     # 00:00, 01:00, 02:00 local
        d = await (await cl.get("/api/events?date_from=2026-12-16&date_to=2026-12-16")).json()
        assert ids(d) == ["e1", "e0"]
        # Load more: the next page keeps the range
        d = await (await cl.get("/api/events?date_from=2026-12-17&date_to=2026-12-17&limit=2")).json()
        assert ids(d) == ["e4", "e3"] and d["more"]
        d = await (await cl.get("/api/events?date_from=2026-12-17&date_to=2026-12-17&limit=2&before=e3")).json()
        assert ids(d) == ["e2"] and not d["more"]
        # since/until still work, and combine with dates (the narrower bound wins)
        d = await (await cl.get("/api/events?date_from=2026-12-17&until=2026-12-16T14:30:00Z")).json()
        assert ids(d) == ["e3", "e2"]
        assert (await cl.get("/api/events?date_from=17-12-2026")).status == 400
        assert (await cl.get("/api/events?since=yesterday")).status == 400
    call(c, fn)


def test_events_api_date_filter_follows_the_configured_zone():
    c = make(tz="UTC")
    c.index.add("events.verified.s1.cam1", ev("late", "2026-12-16T23:30:00+00:00"))
    c.index.add("events.verified.s1.cam1", ev("early", "2026-12-17T00:30:00+00:00"))

    async def fn(cl):
        d = await (await cl.get("/api/events?date_from=2026-12-17&date_to=2026-12-17")).json()
        assert [e["event_id"] for e in d["events"]] == ["early"]
        assert (await (await cl.get("/api/facets")).json())["tz"] == "UTC"
    call(c, fn)


# ---- removing cameras ------------------------------------------------------------------------------------------

def with_cameras(c):
    now = time.time()
    iso = lambda s: dt.datetime.fromtimestamp(now - s, dt.timezone.utc).isoformat()   # noqa: E731
    c.edge_status[("s1", "edge-a")] = {"_received": now, "cameras": {"live-cam": {"state": "playing", "fps": 10}}}
    c.index.add("events.verified.s1.live-cam", ev("l1", iso(60), camera="live-cam"))
    c.index.add("events.verified.s1.old-cam", ev("o1", iso(120), camera="old-cam"))
    c.index.add("events.verified.s2.far-cam", ev("f1", iso(180), site="s2", camera="far-cam"))
    c.note_seen({"site": "s1", "edge": "edge-a", "_received": now - 3600, "cameras": {"old-cam": {"state": "stopped"}}})
    return c


def cams(d):
    return sorted((x["site"], x["camera"]) for x in d["cameras"])


def test_owner_removes_and_restores_a_camera():
    c = with_cameras(make())

    async def fn(cl):
        r = await cl.delete("/api/cameras/s1/old-cam")
        assert r.status == 200, await r.text()
        d = await r.json()
        assert (d["site"], d["camera"], d["still_detected_by"], d["warning"]) == ("s1", "old-cam", [], "")
        assert json.loads(c.removed_kv.data["s1.old-cam"])["camera"] == "old-cam"
        # gone from the camera list, the pickers, the default events list and Health's camera list
        assert ("s1", "old-cam") not in cams(await (await cl.get("/api/cameras")).json())
        f = await (await cl.get("/api/facets")).json()
        assert "old-cam" not in f["cameras"] and "old-cam" not in f["site_cameras"]["s1"]
        e = await (await cl.get("/api/events")).json()
        assert "o1" not in [x["event_id"] for x in e["events"]]
        e = await (await cl.get("/api/events?camera=old-cam")).json()
        assert e["events"] == []
        assert "old-cam" not in [x["camera"] for x in c.seen_list()]
        # nothing deleted: the event is still there, and an owner can ask for it
        assert "o1" in c.index.events
        e = await (await cl.get("/api/events?include_removed=1")).json()
        assert "o1" in [x["event_id"] for x in e["events"]]
        listed = await (await cl.get("/api/cameras?include_removed=1")).json()
        assert next(x for x in listed["cameras"] if x["camera"] == "old-cam")["removed"]["site"] == "s1"
        rm = await (await cl.get("/api/cameras/removed")).json()
        assert [(x["site"], x["camera"]) for x in rm["cameras"]] == [("s1", "old-cam")]
        assert (await cl.delete("/api/cameras/s1/old-cam")).status == 200          # again: no change, still fine
        # restore
        r = await cl.post("/api/cameras/s1/old-cam/restore")
        assert r.status == 200 and (await r.json())["restored"]
        assert "s1.old-cam" not in c.removed_kv.data and not c.removed
        assert ("s1", "old-cam") in cams(await (await cl.get("/api/cameras")).json())
        e = await (await cl.get("/api/events")).json()
        assert "o1" in [x["event_id"] for x in e["events"]]
        assert (await cl.post("/api/cameras/s1/old-cam/restore")).status == 404   # not removed now
    call(c, fn)


def test_removing_a_camera_an_edge_still_detects_warns():
    c = with_cameras(make())

    async def fn(cl):
        d = await (await cl.delete("/api/cameras/s1/live-cam")).json()
        assert d["still_detected_by"] == ["edge-a"]
        assert d["warning"] == ("Still being detected by edge edge-a; to stop detection remove it from that edge's "
                                "detect.toml")
        assert ("s1", "live-cam") not in cams(await (await cl.get("/api/cameras")).json())
        f = await (await cl.get("/api/facets")).json()
        assert "live-cam" not in f["cameras"]
        rm = await (await cl.get("/api/cameras/removed")).json()
        assert rm["cameras"][0]["warning"].startswith("Still being detected by edge edge-a")
    call(c, fn)


def test_remove_validates_names_and_sites():
    c = with_cameras(make(sites=["s1"]))

    async def fn(cl):
        assert (await cl.delete("/api/cameras/s1/bad.name")).status == 400
        assert (await cl.delete("/api/cameras/s1/" + "x" * 65)).status == 400
        assert (await cl.delete("/api/cameras/s2/far-cam")).status == 404          # not a site this console shows
        assert (await cl.post("/api/cameras/s2/far-cam/restore")).status == 404
        assert not c.removed_kv.data
    call(c, fn)


def test_removed_cameras_are_loaded_at_start():
    import asyncio as aio

    from cvkit_verify import names
    kv = FakeKV()
    aio.run(kv.put("s1.old-cam", json.dumps({"site": "s1", "camera": "old-cam", "by": "", "at": "x"}).encode()))
    aio.run(kv.put("junk", b"not json"))
    got = aio.run(names.load_removed(kv))
    assert list(got) == ["s1.old-cam"]


@pytest.mark.parametrize("role", ["reviewer", "viewer"])
def test_only_owners_remove_restore_or_list_removed(role):
    c = with_cameras(make(role=role))
    c.removed["s1.old-cam"] = {"site": "s1", "camera": "old-cam", "by": "", "at": "2026-12-17T00:00:00+00:00"}

    async def fn(cl):
        assert (await cl.delete("/api/cameras/s1/live-cam")).status == 403
        assert (await cl.post("/api/cameras/s1/old-cam/restore")).status == 403
        assert (await cl.get("/api/cameras/removed")).status == 403
        # include_removed is an owner's switch: others still don't see removed cameras or their events
        e = await (await cl.get("/api/events?include_removed=1")).json()
        assert "o1" not in [x["event_id"] for x in e["events"]]
        assert ("s1", "old-cam") not in cams(await (await cl.get("/api/cameras?include_removed=1")).json())
        assert not c.removed_kv.data and "s1.old-cam" in c.removed
    call(c, fn)


def test_an_owner_limited_to_some_sites_removes_only_theirs():
    users = {"boss": auth_.User(role="owner"), "s2-owner": auth_.User(role="owner", sites=["s2"]),
             "s1-viewer": auth_.User(role="viewer", sites=["s1"])}
    c = with_cameras(make(auth=auth_.AuthConfig(mode="basic", users=users)))
    as_ = lambda u: {"X-WebAuth-User": u}   # noqa: E731

    async def fn(cl):
        assert (await cl.delete("/api/cameras/s1/old-cam", headers=as_("s2-owner"))).status == 404
        assert (await cl.delete("/api/cameras/s1/old-cam", headers=as_("s1-viewer"))).status == 403
        r = await cl.delete("/api/cameras/s2/far-cam", headers=as_("s2-owner"))
        assert r.status == 200 and (await r.json())["by"] == "s2-owner"
        r = await cl.delete("/api/cameras/s1/old-cam", headers=as_("boss"))
        assert r.status == 200
        mine = await (await cl.get("/api/cameras/removed", headers=as_("s2-owner"))).json()
        assert [x["camera"] for x in mine["cameras"]] == ["far-cam"]        # not the other site's removal
        everyone = await (await cl.get("/api/cameras/removed", headers=as_("boss"))).json()
        assert [x["camera"] for x in everyone["cameras"]] == ["old-cam", "far-cam"]
        assert (await cl.post("/api/cameras/s1/old-cam/restore", headers=as_("s2-owner"))).status == 404
    call(c, fn)
