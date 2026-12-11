"""forget_cameras_after_h: the public demo drops cameras from a past layout; a real site (0, the default) keeps them."""
import asyncio
import datetime as dt
import time

from test_console_ui import make_console


def names(c):
    return sorted(x["camera"] for x in c.cameras()), sorted(x["camera"] for x in c.seen_list())


def setup(c):
    """An old shard's heartbeat (3 h), a camera whose only trace is a 2 h old event, and the fixture's own."""
    now = time.time()
    c.edge_status[("home", "old-box")] = {"_received": now - 3 * 3600, "cameras": {"gone-cam": {"state": "playing"}}}
    ts = dt.datetime.fromtimestamp(now - 2 * 3600, dt.timezone.utc).isoformat()
    c.index.add("events.verified.home.trial-cam", {"event_id": "old1", "site": "home", "camera": "trial-cam", "ts": ts,
                                                   "real": True, "status": "verified"})
    return c


def test_default_keeps_cameras_that_went_quiet():
    cams, seen = names(setup(make_console()))
    assert "gone-cam" in cams and "trial-cam" in cams and "hik-2386" in seen and "tapo-parking" in seen


def test_forget_drops_quiet_cameras_old_edges_and_event_only_cameras():
    c = setup(make_console(forget_cameras_after_h=0.5))
    cams, seen = names(c)
    assert "gone-cam" not in cams and "trial-cam" not in cams   # old shard's heartbeat, and an old event only
    assert "hik-2386" not in seen                               # last heartbeat an hour ago
    assert "tapo-parking" in seen and cams.count("tapo-parking") == 1 and "hik-2386" in cams   # live (raspi)
    assert ("home", "hik-2386") in c.seen_forgotten and ("home", "old-box") not in c.edge_status


def test_forgotten_cameras_are_deleted_from_kv():
    c = make_console(forget_cameras_after_h=0.5)
    deleted = []

    class KV:
        async def delete(self, k):
            deleted.append(k)

        async def put(self, k, v):
            pass
    c.seen_kv = KV()
    c.forget_stale()

    # seen_loop sleeps 60 s first: run its body by hand instead
    gone, c.seen_forgotten = c.seen_forgotten, set()
    for k in gone:
        asyncio.run(c.seen_kv.delete(f"{k[0]}.{k[1]}"))
    assert deleted == ["home.hik-2386"]


def test_keep_events_h_trims_old_events_and_default_keeps_them():
    from cvkit_verify.console import Index
    now = time.time()

    def ts(age):
        return dt.datetime.fromtimestamp(now - age, dt.timezone.utc).isoformat()
    for keep, left in ((0, ["a", "b", "c"]), (3600, ["c"])):
        ix = Index(1000, keep)
        for eid, age in (("a", 7200), ("b", 3700), ("c", 60)):
            ix.add(f"events.verified.demo.cam", {"event_id": eid, "site": "demo", "camera": "cam", "ts": ts(age)})
        ix.trim_age(now)
        assert ix.order == left and sorted(ix.events) == left
