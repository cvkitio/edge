"""The local recent-detections page (cvkit_detect.view), without NATS."""

import asyncio
import json

from cvkit_detect import view


def ev(eid, kind="start", ts="2027-01-01T05:00:00.000+00:00", label="person", snap=True, **kw):
    d = {"event_id": eid, "kind": kind, "camera": "driveway", "label": label, "confidence": 0.8,
         "max_confidence": 0.9, "ts": ts, "first_seen": ts, **kw}
    if snap:
        d["snapshot"] = {"subject": f"snapshots.home.driveway.{eid}", "bytes": 10}
    return d


def test_end_updates_its_start_and_newest_come_first():
    r = view.Recent(keep=3)
    r.add(ev("a", ts="2027-01-01T05:00:00+00:00"))
    r.add(ev("b", ts="2027-01-01T05:01:00+00:00"))
    r.add(ev("a", kind="end", ts="2027-01-01T05:00:09+00:00", duration_s=9.0))
    got = r.newest()
    assert [e["event_id"] for e in got] == ["b", "a"]
    assert got[1]["ended"] and got[1]["duration_s"] == 9.0 and got[1]["ts"].startswith("2027-01-01T05:00:00")


def test_keeps_only_the_newest_and_ignores_bad_ids():
    r = view.Recent(keep=2)
    for i in range(5):
        r.add(ev(f"e{i}", ts=f"2027-01-01T05:0{i}:00+00:00"))
    r.add(ev("../../etc/passwd"))
    assert [e["event_id"] for e in r.newest()] == ["e4", "e3"]


def test_page_escapes_and_shows_pictures():
    page = view.render([ev("x1", label="<script>"), ev("x2", snap=False)])
    assert "<script>" not in page and "&lt;script&gt;" in page
    assert 'src="/snap/x1.jpg"' in page and "no picture" in page
    assert "No detections yet" in view.render([])


class FakeJS:
    def __init__(self):
        self.asked = []

    async def get_last_msg(self, stream, subject):
        self.asked.append((stream, subject))
        return type("M", (), {"data": b"\xff\xd8jpeg"})()


def test_routes():
    v = view.View("nats://x", "EDGE_DETECT")
    v.js = FakeJS()
    v.recent.add(ev("k1"))

    async def go():
        s, ct, body = await v.route("/")
        assert s == 200 and ct.startswith("text/html") and b"/snap/k1.jpg" in body
        s, ct, body = await v.route("/events.json")
        assert s == 200 and json.loads(body)[0]["event_id"] == "k1"
        s, ct, body = await v.route("/snap/k1.jpg")
        assert s == 200 and ct == "image/jpeg" and body.startswith(b"\xff\xd8")
        assert v.js.asked == [("EDGE_DETECT", "snapshots.home.driveway.k1")]
        assert (await v.route("/snap/nope.jpg"))[0] == 404
        assert (await v.route("/../etc/passwd"))[0] == 404

    asyncio.run(go())


def test_listen_defaults_to_this_machine():
    assert view.parse_listen(":8090") == ("127.0.0.1", 8090)
    assert view.parse_listen("0.0.0.0:9000") == ("0.0.0.0", 9000)
