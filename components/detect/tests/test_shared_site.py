"""Two edge boxes on one site (e.g. a box for the battery cameras beside the main one): each must answer clip,
debug and thumbnail requests only for its own cameras. NATS hands the requester the first reply, so a box that
says "nothing here" for a camera it doesn't have hides the clips on the box that does."""
import asyncio
import json
import types

import pytest

pytest.importorskip("gi")
from cvkit_detect import __main__ as detect_main  # noqa: E402
from cvkit_detect.__main__ import App  # noqa: E402


class FakeNC:
    def __init__(self):
        self.subs, self.sent = {}, []

    async def subscribe(self, subject, cb):
        self.subs[subject] = cb

    async def publish(self, subject, data, headers=None):
        self.sent.append((subject, data, headers))


def msg(subject, body=b"{}"):
    return types.SimpleNamespace(subject=subject, data=body, reply="_INBOX.x", headers=None)


def app_with(tmp_path, cameras):
    a = App.__new__(App)
    a.cfg = types.SimpleNamespace(clips=types.SimpleNamespace(dir=str(tmp_path)),
                                  cameras=[types.SimpleNamespace(site="s1", name=n) for n in cameras])
    a.cams = [types.SimpleNamespace(site="s1", cam=types.SimpleNamespace(site="s1", name=n), debug=None,
                                    keyframe=lambda: None, wake=None) for n in cameras]
    return a


def test_a_box_stays_quiet_about_cameras_it_does_not_have(tmp_path):
    d = tmp_path / "s1" / "gate"
    d.mkdir(parents=True)
    (d / "c1.json").write_text(json.dumps({"events": ["e1"], "end": 10, "file": "s1/gate/c1.mp4"}))
    (d / "c1.mp4").write_bytes(b"\0" * 10)
    ours, other = app_with(tmp_path, ["gate"]), app_with(tmp_path / "elsewhere", ["battery-cam"])

    async def run(app, subject, body=b"{}"):
        nc = FakeNC()
        await app._debug_api(nc)
        await app._thumbs(nc)
        prefix = subject.rsplit(".", 1)[0] + ".*"
        await nc.subs[prefix](msg(subject, body))
        # Requests are answered in their own tasks (spawn()); wait for those before reading what was sent.
        while detect_main._REQUESTS:
            await asyncio.gather(*list(detect_main._REQUESTS))
        return nc.sent

    async def main():
        assert json.loads((await run(ours, "edge.clips.s1.gate"))[0][1])[0]["events"] == ["e1"]
        assert await run(other, "edge.clips.s1.gate") == []          # silent, not "[]"
        got = await run(ours, "edge.clip.s1.gate", json.dumps({"file": "s1/gate/c1.mp4"}).encode())
        assert got[0][2]["Cvkit-Total"] == "10"
        assert await run(other, "edge.clip.s1.gate", json.dumps({"file": "s1/gate/c1.mp4"}).encode()) == []
        assert await run(other, "edge.debug.s1.gate") == []
        assert await run(other, "edge.thumb.s1.gate", b"640") == []
        thumb = await run(ours, "edge.thumb.s1.gate", b"640")      # ours, but no picture yet: says so
        assert thumb and "not streaming" in thumb[0][2]["Cvkit-Error"]
    asyncio.run(main())


def test_wake_answers_only_for_cameras_this_box_has(tmp_path):
    a = app_with(tmp_path, ["battery-cam", "gate"])
    battery = a.cams[0]
    battery.wake = types.SimpleNamespace(status=lambda: {"state": "asleep"})
    battery.wake_request = lambda: True

    async def main():
        nc = FakeNC()
        await a._wake_api(nc)
        on_wake = nc.subs["edge.wake.s1.*"]
        await on_wake(msg("edge.wake.s1.far-cam"))                 # another box's camera: no reply at all
        assert nc.sent == []
        await on_wake(msg("edge.wake.s1.battery-cam"))
        assert json.loads(nc.sent[-1][1]) == {"ok": True, "queued": True, "state": "asleep"}
        await on_wake(msg("edge.wake.s1.gate"))                    # ours, not a battery camera: says so
        assert json.loads(nc.sent[-1][1]) == {"ok": False, "error": "not a battery camera on this edge"}
        assert len(nc.sent) == 2
    asyncio.run(main())
