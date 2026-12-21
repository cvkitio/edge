"""Clips in the console: HLS endpoints, the legacy MP4 path, the disk cache and prefetch, against a fake edge box
that answers edge.clips / edge.clip like cvkit-detect does (chunks of up to 512 KB, Cvkit-Total)."""

import asyncio
import datetime as dt
import json
import os
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from cvkit_verify import auth as auth_, clipstore
from cvkit_verify.console import Console, ConsoleConfig

CHUNK = 512 * 1024


class Msg:
    def __init__(self, data=b"", headers=None):
        self.data, self.headers = data, headers or {}


class FakeEdge:
    """An edge box's clip API over 'NATS': files by path, with a per-request delay to stand in for the link."""

    def __init__(self, files: dict[str, bytes], clips: dict[str, list[dict]], delay: float = 0.0, bps: float = 0):
        self.files, self.clips, self.delay, self.bps = files, clips, delay, bps
        self.requests: list[tuple[str, dict]] = []
        self.inflight = self.max_inflight = 0
        self.is_connected = True

    async def request(self, subject, payload, timeout=5):
        body = json.loads(payload)
        self.requests.append((subject, body))
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            await asyncio.sleep(self.delay)
            kind, site, cam = subject.split(".")[1:4]
            if kind == "clips":
                return Msg(json.dumps(self.clips.get(f"{site}/{cam}", [])).encode())
            f = body.get("file", "")
            if kind != "clip" or not f.startswith(f"{site}/{cam}/") or f not in self.files:
                return Msg(b"", {"Cvkit-Error": "no such clip"})
            data = self.files[f]
            off = int(body.get("offset") or 0)
            chunk = data[off:off + CHUNK]
            if self.bps:
                await asyncio.sleep(len(chunk) * 8 / self.bps)
            return Msg(chunk, {"Cvkit-Total": str(len(data))})
        finally:
            self.inflight -= 1


def segs(n, size):
    return [{"name": f"seg{i:05d}.m4s", "duration": 1.0, "bytes": size, "start": 1_766_000_000.0 + i} for i in range(n)]


def hls_meta(start=1_766_000_000.0):
    return {"origin": start, "segment_s": 1.0, "dir": "home/cam1/c1.hls", "renditions": [
        {"name": "main", "codec": "h265", "codecs": "hvc1.1.6.L120.90", "width": 2560, "height": 1440, "fps": 10.0,
         "bandwidth": 4_000_000, "average_bandwidth": 3_000_000, "start": start + 0.03, "duration": 4.0,
         "segments": segs(4, 600_000)},
        {"name": "sub", "codec": "h264", "codecs": "avc1.4d401f", "width": 640, "height": 360, "fps": 10.0,
         "bandwidth": 500_000, "average_bandwidth": 400_000, "start": start, "duration": 4.0,
         "segments": segs(4, 60_000)}]}


def edge_files(meta):
    files = {"home/cam1/c1.mp4": os.urandom(1_300_000)}   # 3 chunks
    for r in meta["renditions"]:
        files[f"home/cam1/c1.hls/{r['name']}/init.mp4"] = os.urandom(700)
        for s in r["segments"]:
            files[f"home/cam1/c1.hls/{r['name']}/{s['name']}"] = os.urandom(s["bytes"])
    return files


def make(tmp_path, *, with_hls=True, delay=0.0, bps=0, cache_mb=50.0, **cfg):
    c = Console(ConsoleConfig(clip_cache_dir=str(tmp_path / "cache"), clip_cache_mb=cache_mb, **cfg))
    now = time.time()
    ts = dt.datetime.fromtimestamp(now - 30, dt.timezone.utc).isoformat()
    for eid, site in (("e1", "home"), ("e9", "away")):
        c.index.add(f"events.verified.{site}.cam1", {"event_id": eid, "site": site, "camera": "cam1", "ts": ts,
                                                     "real": True, "status": "verified"})
    meta = {"schema": "cvkit.clip.v1", "site": "home", "camera": "cam1", "events": ["e1"], "start": now - 40,
            "end": now - 20, "source": "main", "file": "home/cam1/c1.mp4"}
    h = hls_meta()
    if with_hls:
        meta["hls"] = h
    other = {**meta, "site": "away", "events": ["e9"], "file": "away/cam1/c1.mp4"}
    files = edge_files(h)
    files["away/cam1/c1.mp4"] = b"x" * 10
    c.nc = FakeEdge(files, {"home/cam1": [meta], "away/cam1": [other]}, delay, bps)
    return c


def run(c, fn):
    async def go():
        async with TestClient(TestServer(c.app())) as cl:
            return await fn(cl)
    return asyncio.run(go())


def test_hls_master_media_playlists_and_segments(tmp_path):
    c = make(tmp_path)
    files = c.nc.files

    async def fn(cl):
        r = await cl.get("/api/events/e1/hls")
        assert r.status == 200
        info = await r.json()
        assert [x["name"] for x in info["renditions"]] == ["sub", "main"]         # lowest first
        assert info["renditions"][1]["label"] == "1440p (full)" and info["master"] == "hls/master.m3u8"
        m = await (await cl.get("/api/events/e1/hls/master.m3u8")).text()
        lines = m.splitlines()
        assert lines[0] == "#EXTM3U"
        assert 'BANDWIDTH=500000,AVERAGE-BANDWIDTH=400000,RESOLUTION=640x360,CODECS="avc1.4d401f",FRAME-RATE=10.000' in m
        assert lines.index("sub/index.m3u8") < lines.index("main/index.m3u8")
        assert not any(x.startswith(("/", "http")) for x in lines if not x.startswith("#"))   # relative URLs only
        p = await cl.get("/api/events/e1/hls/main/index.m3u8")
        assert p.headers["Content-Type"].startswith("application/vnd.apple.mpegurl")
        pl = await p.text()
        assert '#EXT-X-MAP:URI="init.mp4"' in pl and "#EXT-X-ENDLIST" in pl and "#EXT-X-TARGETDURATION:1" in pl
        assert "#EXT-X-PROGRAM-DATE-TIME:2025-12-17T19:33:21.000Z" in pl
        n = len(c.nc.requests)
        r = await cl.get("/api/events/e1/hls/main/seg00001.m4s")
        assert r.status == 200 and await r.read() == files["home/cam1/c1.hls/main/seg00001.m4s"]
        assert r.headers["Content-Type"] == "video/iso.segment"
        assert len(c.nc.requests) == n + 2                    # 600 kB: two chunks, nothing else
        r = await cl.get("/api/events/e1/hls/sub/init.mp4")
        assert await r.read() == files["home/cam1/c1.hls/sub/init.mp4"]
        n = len(c.nc.requests)
        r = await cl.get("/api/events/e1/hls/main/seg00001.m4s", headers={"Range": "bytes=10-19"})
        assert r.status == 206 and await r.read() == files["home/cam1/c1.hls/main/seg00001.m4s"][10:20]
        assert len(c.nc.requests) == n                        # from the disk cache
        for bad in ("main/seg00009.m4s", "main/../../c1.mp4", "main/index.json", "other/init.mp4", "main/x.m4s"):
            assert (await cl.get(f"/api/events/e1/hls/{bad}")).status == 404, bad
        assert not any(b.get("file", "").endswith("seg00009.m4s") for _, b in c.nc.requests)
    run(c, fn)


def test_older_edge_falls_back_to_the_mp4(tmp_path):
    c = make(tmp_path, with_hls=False)

    async def fn(cl):
        r = await cl.get("/api/events/e1/hls")
        assert r.status == 404 and r.headers.get("X-Clip-Fallback") == "clip"
        assert (await cl.get("/api/events/e1/hls/master.m3u8")).status == 404
        r = await cl.get("/api/events/e1/clip")
        assert r.status == 200 and await r.read() == c.nc.files["home/cam1/c1.mp4"]
        assert r.headers["X-Clip-Source"] == "main"
    run(c, fn)


def test_mp4_chunks_are_pipelined_and_streamed_then_served_from_cache(tmp_path):
    c = make(tmp_path, delay=0.05)
    data = c.nc.files["home/cam1/c1.mp4"]

    async def fn(cl):
        r = await cl.get("/api/events/e1/clip", headers={"Range": "bytes=0-"})
        assert r.status == 206 and r.headers["Content-Range"] == f"bytes 0-{len(data) - 1}/{len(data)}"
        assert int(r.headers["Content-Length"]) == len(data)
        assert await r.read() == data
        assert c.nc.max_inflight >= 2                      # the 2nd and 3rd chunk asked for together
        n = len(c.nc.requests)
        r = await cl.get("/api/events/e1/clip", headers={"Range": "bytes=100-199"})
        assert r.status == 206 and r.headers["Content-Range"] == f"bytes 100-199/{len(data)}"
        assert await r.read() == data[100:200]
        r = await cl.get("/api/events/e1/clip", headers={"Range": "bytes=-50"})
        assert await r.read() == data[-50:]
        assert len(c.nc.requests) == n
    run(c, fn)


def test_range_request_on_a_cold_cache_fetches_then_serves(tmp_path):
    c = make(tmp_path)
    data = c.nc.files["home/cam1/c1.mp4"]

    async def fn(cl):
        r = await cl.get("/api/events/e1/clip", headers={"Range": "bytes=0-1"})   # Safari's first probe
        assert r.status == 206 and await r.read() == data[:2]
    run(c, fn)


def test_two_requests_for_one_segment_share_one_fetch(tmp_path):
    c = make(tmp_path, delay=0.05)

    async def fn(cl):
        a, b = await asyncio.gather(cl.get("/api/events/e1/hls/main/seg00000.m4s"),
                                    cl.get("/api/events/e1/hls/main/seg00000.m4s"))
        assert await a.read() == await b.read() == c.nc.files["home/cam1/c1.hls/main/seg00000.m4s"]
        fetched = [b_ for s, b_ in c.nc.requests if b_.get("file", "").endswith("main/seg00000.m4s")]
        assert len(fetched) == 2                            # two chunks, fetched once
    run(c, fn)


def test_edge_errors_and_missing_clips(tmp_path):
    c = make(tmp_path)
    c.nc.files.pop("home/cam1/c1.hls/sub/seg00002.m4s")

    async def fn(cl):
        assert (await cl.get("/api/events/e1/hls/sub/seg00002.m4s")).status == 404
        assert (await cl.get("/api/events/nope/hls")).status == 404
        c.nc.clips["home/cam1"] = []
        c.clip_metas.clear()
        r = await cl.get("/api/events/e1/hls")
        assert r.status == 404 and "no clip" in await r.text()
    run(c, fn)


def test_site_limited_user_cannot_reach_another_sites_clip(tmp_path):
    c = make(tmp_path)
    c.cfg.auth = auth_.AuthConfig(mode="basic", users={"guard": auth_.User(role="viewer", sites=["home"])})

    async def fn(cl):
        h = {"X-WebAuth-User": "guard"}
        assert (await cl.get("/api/events/e1/hls/master.m3u8", headers=h)).status == 200
        for path in ("/api/events/e9/hls", "/api/events/e9/hls/master.m3u8", "/api/events/e9/hls/sub/init.mp4",
                     "/api/events/e9/clip"):
            assert (await cl.get(path, headers=h)).status == 404, path
        assert not any(".away." in s for s, _ in c.nc.requests)
    run(c, fn)


def test_disk_cache_evicts_least_recently_used(tmp_path):
    d = clipstore.DiskCache(str(tmp_path), 250)
    d.put("a.m4s", b"a" * 100)
    d.put("b.m4s", b"b" * 100)
    assert d.get("a.m4s")                 # a is now the most recent
    d.put("c.m4s", b"c" * 100)
    assert d.get("b.m4s") is None and d.get("a.m4s") and d.get("c.m4s")
    assert d.total == 200 and len(os.listdir(tmp_path)) == 2
    d.put("big.mp4", b"x" * 1000)         # bigger than the cache: kept alone until the next file
    assert d.get("big.mp4") and d.total == 1000
    d.put("d.m4s", b"d" * 10)
    assert d.get("big.mp4") is None and d.get("d.m4s")
    open(os.path.join(tmp_path, "stale.part"), "wb").write(b"zz")
    again = clipstore.DiskCache(str(tmp_path), 250)   # a restart keeps what's there, drops half-written files
    assert again.get("d.m4s") and not os.path.exists(os.path.join(tmp_path, "stale.part"))


def test_prefetch_fetches_the_sub_rendition_of_an_alert(tmp_path):
    c = make(tmp_path)

    async def go():
        msg = type("M", (), {"subject": "alerts.home.cam1", "data": json.dumps({"event_id": "e1", "site": "home"}).encode()})
        await c._on_msg(msg)
        for _ in range(100):
            if c.prefetch_log:
                break
            await asyncio.sleep(0.02)
    asyncio.run(go())
    (rec,) = c.prefetch_log
    assert rec["outcome"] == "done" and rec["files"] == 5
    got = {b["file"] for _, b in c.nc.requests if "file" in b}
    assert got == {"home/cam1/c1.hls/sub/init.mp4"} | {f"home/cam1/c1.hls/sub/seg0000{i}.m4s" for i in range(4)}
    assert c.clips.cache.get("home/cam1/home/cam1/c1.hls/sub/seg00003.m4s")


def test_prefetch_stops_on_a_slow_link_and_skips_old_edges(tmp_path):
    c = make(tmp_path, bps=100_000)                    # 100 kbit/s: 60 kB takes ~5 s
    c.cfg.prefetch_min_kbps = 200
    asyncio.run(c._prefetch("e1", wait_s=0.01))
    assert c.prefetch_log[-1]["outcome"].startswith("stopped: slow link") and c.prefetch_log[-1]["files"] == 2
    c = make(tmp_path / "b", with_hls=False)
    asyncio.run(c._prefetch("e1", wait_s=0.01))
    assert c.prefetch_log[-1]["outcome"] == "no HLS (older edge)"
    c = make(tmp_path / "c")
    c.nc.clips["home/cam1"] = []
    asyncio.run(c._prefetch("e1", wait_s=0.01, give_up_s=0.05))
    assert c.prefetch_log[-1]["outcome"] == "no clip"


def test_replayed_old_alerts_are_not_prefetched(tmp_path):
    c = make(tmp_path)
    c.index.events["e1"]["ts"] = dt.datetime.fromtimestamp(time.time() - 3600, dt.timezone.utc).isoformat()

    async def go():
        msg = type("M", (), {"subject": "alerts.home.cam1", "data": json.dumps({"event_id": "e1"}).encode()})
        await c._on_msg(msg)
        await asyncio.sleep(0.05)
    asyncio.run(go())
    assert not c.nc.requests and not c.prefetching


@pytest.mark.parametrize("link", [(0.3, 4_000_000), (0.15, 20_000_000)])
def test_startup_first_segment_beats_the_whole_mp4(tmp_path, link):
    """Time to the first playable bytes over a slow link: the old path waited for the whole MP4 (sequential
    chunks); HLS needs the master, a media playlist, init and one segment. Printed with -s."""
    delay, bps = link
    c = make(tmp_path, delay=delay, bps=bps)

    async def fn(cl):
        t = time.monotonic()
        for p in ("hls", "hls/master.m3u8", "hls/sub/index.m3u8", "hls/sub/init.mp4", "hls/sub/seg00000.m4s"):
            assert (await cl.get(f"/api/events/e1/{p}")).status == 200
        hls_s = time.monotonic() - t
        # the old console: whole file, one chunk at a time, before the first byte
        c.clip_metas.clear()
        t = time.monotonic()
        await c.clip_meta("e1")
        off, total = 0, 1
        while off < total:
            m = await c.nc.request("edge.clip.home.cam1", json.dumps({"file": "home/cam1/c1.mp4", "offset": off}).encode())
            off, total = off + len(m.data), int(m.headers["Cvkit-Total"])
        old_s = time.monotonic() - t
        print(f"\nlink {delay * 1000:.0f} ms + {bps / 1e6:.0f} Mbit/s: HLS first segment {hls_s:.2f} s, "
              f"whole MP4 before (old) {old_s:.2f} s")
        assert hls_s < old_s
    run(c, fn)
