"""Browser tests of the console UI against the real console backend with sample data (no NATS, no edge).

Runs headless Chromium through Playwright. Every test fails on any uncaught page error or console error, so a
script that doesn't parse (the 6 Dec 'v already declared' outage) can't ship. deploy.sh runs these before building.

  uv run --with pytest --with playwright pytest -q tests/test_console_ui.py
"""

from __future__ import annotations

import asyncio
import datetime as dt
import glob
import json
import os
import re
import socket
import threading
import time

import pytest

pw = pytest.importorskip("playwright.sync_api")

CHROME = (os.environ.get("CVKIT_UI_CHROME")
          or next(iter(sorted(glob.glob(os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux64/chrome")))), ""))
if not CHROME:
    pytest.skip("no Chromium found (set CVKIT_UI_CHROME)", allow_module_level=True)


class FakeEntry:
    def __init__(self, value, revision=1):
        self.value, self.revision = value, revision


class FakeKV:
    def __init__(self, data=None):
        self.data = dict(data or {})
        self.puts = []

    async def get(self, k):
        if k not in self.data:
            raise KeyError(k)
        return FakeEntry(self.data[k])

    async def put(self, k, v):
        self.data[k] = v
        self.puts.append((k, v))
        return len(self.puts)

    async def update(self, k, v, last=0):
        return await self.put(k, v)

    async def delete(self, k):
        self.data.pop(k, None)

    async def keys(self):
        if not self.data:
            raise RuntimeError("no keys")
        return list(self.data)


class FakeMsg:
    def __init__(self, data, headers=None):
        self.data, self.headers = data, headers or {}


CLIP = {"mp4": b"", "start": 0.0}   # a real 3 s clip for event e2 when ffmpeg is installed (see make_clip)
HLS = {"files": {}, "meta": None}    # event e1's clip as HLS (360p + 720p) and its MP4, from make_hls


def make_clip(start: float) -> bytes:
    """30 frames, keyframe every 10, H.264 in MP4 with the index first: what the edge writes, but made locally."""
    import shutil
    import subprocess
    import tempfile
    if not shutil.which("ffmpeg"):
        return b""
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "c.mp4")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=10", "-t", "3",
                        "-c:v", "libx264", "-g", "10", "-bf", "0", "-pix_fmt", "yuv420p", "-movflags", "+faststart", out],
                       check=True)
        return open(out, "rb").read()


def make_hls(start: float) -> None:
    """Event e1's clip as a newer edge writes it: two fMP4 renditions with playlists, and the progressive MP4."""
    import re
    import shutil
    import subprocess
    import tempfile
    if not shutil.which("ffmpeg"):
        return
    files, rends = {}, []
    with tempfile.TemporaryDirectory() as d:
        for name, size in (("sub", "640x360"), ("main", "1280x720")):
            os.makedirs(os.path.join(d, name))
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc=size={size}:rate=10", "-t", "3",
                            "-c:v", "libx264", "-g", "10", "-bf", "0", "-pix_fmt", "yuv420p", "-f", "hls", "-hls_time", "1",
                            "-hls_playlist_type", "vod", "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4",
                            "-hls_segment_filename", os.path.join(d, name, "seg%05d.m4s"), os.path.join(d, name, "index.m3u8")],
                           check=True)
            pl = open(os.path.join(d, name, "index.m3u8")).read()
            segs, t = [], start
            for dur, seg in re.findall(r"#EXTINF:([\d.]+),\s*\n(seg\d+\.m4s)", pl):
                segs.append({"name": seg, "duration": float(dur), "start": t,
                             "bytes": os.path.getsize(os.path.join(d, name, seg))})
                t += float(dur)
            for f in os.listdir(os.path.join(d, name)):
                files[f"home/tapo-parking/c.hls/{name}/{f}"] = open(os.path.join(d, name, f), "rb").read()
            w, h = map(int, size.split("x"))
            rends.append({"name": name, "codec": "h264", "codecs": "avc1.64001f", "width": w, "height": h, "fps": 10.0,
                          "bandwidth": 300_000 * (1 + 3 * (name == "main")), "average_bandwidth": 200_000, "start": start,
                          "duration": 3.0, "segments": segs})
        mp4 = os.path.join(d, "c.mp4")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=10", "-t", "3",
                        "-c:v", "libx264", "-g", "10", "-bf", "0", "-pix_fmt", "yuv420p", "-movflags", "+faststart", mp4],
                       check=True)
        files["home/tapo-parking/c.mp4"] = open(mp4, "rb").read()
    HLS["files"] = files
    HLS["meta"] = {"file": "home/tapo-parking/c.mp4", "events": ["e1"], "start": start, "end": start + 3,
                   "source": "main", "hls": {"dir": "home/tapo-parking/c.hls", "origin": start, "renditions": rends}}


class FakeNC:
    is_connected = True

    def __init__(self):
        self.asked = []
        self.requests = []

    async def request(self, subject, payload, timeout=5):
        self.requests.append(subject)
        if subject == "edge.thumb.home.argus-gate":     # a battery camera asleep, no picture since start
            return FakeMsg(b"", {"Cvkit-Error": "battery camera asleep: no picture yet; next look in 300 s",
                                 "Cvkit-Wake": "asleep"})
        if subject == "edge.wake.home.argus-gate":
            return FakeMsg(json.dumps({"ok": True, "queued": True, "state": "asleep", "pending": "request"}).encode())
        if subject.startswith("edge.debug."):
            now = time.time()
            return FakeMsg(json.dumps({"entries": [
                {"t": now - 30, "kind": "gate", "action": "open", "z": 4.2, "floor": 900, "reason": "size", "open_s": 0},
                {"t": now - 29, "kind": "slot", "action": "got", "slot": "tier1-h264-0"},
                {"t": now - 28.0, "kind": "frames", "n": 10, "best": {}, "tracks": [], "low": {"car": 0.31}},
                {"t": now - 27.0, "kind": "frames", "n": 10, "best": {"person": 0.81}, "tracks": [7], "low": {}},
                {"t": now - 26, "kind": "track", "track": 7, "label": "person", "outcome": "event"},
                {"t": now - 25, "kind": "event", "action": "start", "event_id": "e1", "label": "person", "confidence": 0.81},
                {"t": now - 10, "kind": "clip", "file": "home/cam/x.mp4", "seconds": 16.2, "events": ["e1"]}]}).encode())
        if subject.startswith("edge.clips."):
            if HLS["meta"] and ".tapo-parking" in subject:
                return FakeMsg(json.dumps([HLS["meta"]]).encode())
            if CLIP["mp4"] and ".hik-2386" in subject:
                return FakeMsg(json.dumps([{"file": "home/hik-2386/x.mp4", "events": ["e2"], "start": CLIP["start"],
                                            "end": CLIP["start"] + 3, "source": "sub"}]).encode())
            return FakeMsg(b"[]")
        if subject.startswith("edge.clip.") and json.loads(payload)["file"] in HLS["files"]:
            body = json.loads(payload)
            data = HLS["files"][body["file"]]
            self.asked.append(body["file"])
            return FakeMsg(data[body["offset"]:body["offset"] + 64_000], {"Cvkit-Total": str(len(data))})
        if subject.startswith("edge.clip.") and CLIP["mp4"]:
            off = json.loads(payload)["offset"]
            return FakeMsg(CLIP["mp4"][off:off + 64_000], {"Cvkit-Total": str(len(CLIP["mp4"]))})
        if subject.startswith("edge.thumb."):
            return FakeMsg(b"", {"Cvkit-Error": "no recent picture"})
        raise asyncio.TimeoutError()


def make_console(**cfg):
    import tempfile
    from cvkit_verify.console import Console, ConsoleConfig
    c = Console(ConsoleConfig(clip_cache_dir=tempfile.mkdtemp(prefix="cvkit-ui-clips-"), **cfg))
    c.nc, c.vkv, c.names_kv, c.push_kv, c.kv = FakeNC(), FakeKV(), FakeKV(), FakeKV(), FakeKV()
    c.removed_kv = FakeKV()
    c.names = {"home.tapo-parking": "Parking area"}

    class NoJS:   # JetStream isn't there in tests: every call fails like a stopped server would
        def __getattr__(self, name):
            async def fail(*a, **k):
                raise RuntimeError("no JetStream in tests")
            return fail
    c.js = NoJS()
    from cvkit_verify import investigations as invlib
    c.inv = invlib.Investigations(invlib.MemoryInvestigationStore())
    c.storage = {"checked": dt.datetime.now(dt.timezone.utc).isoformat(), "items": [
        {"kind": "stream", "where": "hub", "name": "DETECT", "bytes": 2e9, "limit": 8e9, "pct": 25.0,
         "max_age_s": 30 * 86400, "growth_bps": 1000.0, "levels_off": 4e9}]}
    now = time.time()
    c.note_seen({"site": "home", "edge": "pi", "_received": now - 5,      # a camera streaming now
                 "cameras": {"tapo-parking": {"state": "playing", "fps": 9.8}}})
    c.note_seen({"site": "home", "edge": "pi", "_received": now - 3600,   # one last heard from an hour ago
                 "cameras": {"hik-2386": {"state": "playing", "fps": 10.0}}})
    if not CLIP["mp4"]:
        CLIP.update(mp4=make_clip(now - 121.5), start=now - 121.5)       # event e2 is 1.5 s into it
    if HLS["meta"] is None:
        make_hls(now - 61.5)                                             # event e1 is 1.5 s into it
    for i, (cam, label, real, status) in enumerate([("tapo-parking", "car", True, "verified"),
                                                    ("hik-2386", "person", True, "verified"),
                                                    ("tapo-parking", "truck", False, "verified"),
                                                    ("hik-2386", "person", None, "hailo")]):
        ts = dt.datetime.fromtimestamp(now - 60 * (i + 1), dt.timezone.utc).isoformat()
        c.index.add(f"events.verified.home.{cam}", {
            "event_id": f"e{i + 1}", "site": "home", "camera": cam, "ts": ts, "real": real, "status": status,
            "claim": {"label": label, "confidence": 0.7, "bbox": [0.1, 0.1, 0.4, 0.6]},
            "verdict": {"real": real, "label": label, "confidence": 0.9, "description": "test event",
                        **({"others": {"animal": 2, "kinds": ["2 dogs"]}} if cam == "hik-2386" else {})}
            if real is not None else None,
            "model": "test/model", "cost": 0.0002, "mode": "hailo" if status == "hailo" else "cloud",
            # e3: a verdict replayed from a recording (the public demo's looped feeds), not asked live
            "replayed": {"source": "replay", "match": "hit", "distance": 0.08, "of": "r1",
                         "recorded_at": ts} if i == 2 else None})
    c.index.add("alerts.home.hik-2386", {"event_id": "e2", "rule": "person after hours", "sinks": ["app"]})
    c.edge_status[("home", "raspi")] = {"_received": now, "model": "yolox_tiny", "cameras": {
        "tapo-parking": {"state": "playing", "fps": 14.5, "tier1_fps": 2.0, "gate": "open", "gate_duty": 0.4},
        "hik-2386": {"state": "playing", "fps": 25.0, "tier1_fps": 0.5, "gate": "closed", "gate_duty": 0.1},
        "argus-gate": {"state": "asleep", "fps": 0.0, "gate": "closed", "gate_duty": 0.0, "mode": "wake",
                       "wake": {"state": "asleep", "every_s": 600, "seconds": 6, "on_motion": True,
                                "last_wake": now - 120, "last_reason": "motion", "next_wake": now + 480,
                                "pending": None, "wakes": 3, "failures": 0, "motion_events": 2}}},
        "sys": {"cores": 16, "cpu_proc_pct": 184.0, "cpu_limit_cores": 4.0, "rss_mb": 678.2}}
    for i in range(40):                  # 20 minutes of heartbeats; the model saturates in the last ten
        hot = i >= 20
        c.hist.add({"site": "home", "edge": "raspi", "_received": now - (40 - i) * 30, "published": i * 3,
                    "queue": 0, "sys": {"cores": 4, "cpu_proc_pct": 150 + i, "cpu_host_pct": 50, "mem_host_pct": 40,
                                        "net_rx_kbps": 8000, "net_tx_kbps": 500, "disk_pct": 33, "clips_mb": 4200},
                    "tier1": {"slots": 4, "busy_avg": 3.6 if hot else 1.2, "busy_peak": 4 if hot else 2,
                              "waiting_peak": 2 if hot else 0, "backlog_frames": 30 if hot else 0, "dropped": i,
                              "denied": i, "runs_per_s": 19.0 if hot else 6.0, "infer_ms": 50.0,
                              "infer_p95_ms": 60.0, "wait_ms": 120.0 if hot else 5.0, "model_busy": 0.95 if hot else 0.3},
                    "cameras": {"tapo-parking": {"state": "playing", "fps": 14.5, "gate": "open", "tier1_fps": 8}}})
    c.verify_status = {"_received": now, "spent_today": 0.01, "budget": 2.0, "model": "test/model",
                       "cloud": {"enabled": True, "sample_pct": 0.0}}
    return c


def serve(c):
    from aiohttp import web
    loop = asyncio.new_event_loop()
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()

    async def start():
        runner = web.AppRunner(c.app())
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", port).start()

    loop.run_until_complete(start())
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    return loop, f"http://127.0.0.1:{port}"


@pytest.fixture(scope="module")
def server():
    c = make_console()
    loop, url = serve(c)
    yield c, url
    loop.call_soon_threadsafe(loop.stop)


def make_site_console(role="reviewer"):
    """A reviewer (or viewer) console straight on an edge's NATS: Tier 1 events only, no cvkit-verify, one site of two."""
    from cvkit_verify import console as cmod
    c = make_console(role=role, sites=["home"], nats_monitor="", verified_stream="", detect_stream="EDGE_DETECT")
    c.index = cmod.Index(c.cfg.max_events)
    c.index.sites = {"home"}
    c.events_from, c.vkv = "detect", None
    c.edge_status[("other", "box")] = {"_received": time.time(), "cameras": {"far-cam": {"state": "playing"}}}
    c.edge_status = {k: v for k, v in c.edge_status.items() if c.site_ok(k[0])}   # what _on_status keeps
    now = time.time()
    for i, (site, cam, label) in enumerate([("home", "tapo-parking", "car"), ("home", "hik-2386", "person"),
                                            ("other", "far-cam", "person")]):
        ts = dt.datetime.fromtimestamp(now - 60 * (i + 1), dt.timezone.utc).isoformat()
        c.add_detect(f"events.detect.{site}.{cam}", {
            "schema": "cvkit.detect.v1", "event_id": f"d{i + 1}", "kind": "start", "site": site, "camera": cam,
            "edge": "box", "ts": ts, "label": label, "confidence": 0.6, "max_confidence": 0.6,
            "bbox": [0.1, 0.1, 0.4, 0.6], "model": "yolo"})
    c.add_detect("events.detect.home.hik-2386", {"event_id": "d2", "kind": "end", "site": "home", "max_confidence": 0.9})
    return c


@pytest.fixture(scope="module")
def site_server():
    c = make_site_console()
    loop, url = serve(c)
    yield c, url
    loop.call_soon_threadsafe(loop.stop)


@pytest.fixture(scope="module")
def demo_server():
    """The public demo: a viewer console (read-only, no review marks) on the demo edge's NATS."""
    c = make_site_console(role="viewer")
    loop, url = serve(c)
    yield c, url
    loop.call_soon_threadsafe(loop.stop)


@pytest.fixture()
def page(server):
    with pw.sync_playwright() as p:
        b = p.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
        pg = b.new_page(viewport={"width": 1280, "height": 900})
        errors = []
        pg.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        pg.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}")
              if m.type == "error" and "Failed to load resource" not in m.text else None)
        pg.errors = errors
        yield pg
        b.close()
        assert not errors, errors


def test_events_list_and_event_dialog(server, page):
    _, url = server
    page.goto(url + "/#events")
    page.wait_for_selector(".ev")
    assert page.locator(".ev").count() == 4
    assert "Parking area" in page.locator("#ev-grid").inner_text()       # friendly name, not the id
    assert "?w=" in page.locator(".ev img.thumb").first.get_attribute("src")   # cards ask for small thumbnails
    page.locator(".ev").first.click()
    page.wait_for_selector("#dlg[open]")
    assert "Event id" in page.locator("#d-kv").inner_text()
    assert page.locator("#d-clip").is_visible()                            # play button over the snapshot
    page.click("#d-clip")                                                  # no clip: explains, puts the snapshot back
    page.wait_for_function("document.querySelector('#d-clip-note').textContent.includes('lip')")
    page.wait_for_function("!document.querySelector('#d-img').hidden && document.querySelector('#d-video').hidden")
    assert page.locator("#d-clip").is_visible()
    page.click("#d-zoom")                                                  # zoom opens as a popup over the dialog
    page.wait_for_selector("#d-zoomed[open]")
    page.wait_for_function("document.querySelector('#d-zoom-note').textContent.includes(\"Couldn't enlarge\")")
    assert not page.locator("#d-zoom").is_disabled()
    page.click("#zoom-close")
    page.wait_for_selector("#d-zoomed:not([open])", state="attached")
    assert page.locator("#dlg[open]").count() == 1                         # the event dialog stays open
    page.click("#d-debug")
    page.wait_for_selector("#dbg-dlg[open]")
    page.wait_for_selector("#dbg-table tr")
    text = page.locator("#dbg-table").inner_text()
    assert "Motion gate opened" in text and "Saw person 0.81" in text and "Clip written" in text


def test_event_dialog_shows_what_else_is_in_view(server, page):
    _, url = server
    page.goto(url + "/#events")
    page.wait_for_selector(".ev")
    page.locator('.ev[data-id="e2"]').click()
    page.wait_for_selector("#dlg[open]")
    kv = page.locator("#d-kv").inner_text()
    assert "Also in view" in kv and "2 dogs" in kv
    page.keyboard.press("Escape")
    page.locator('.ev[data-id="e1"]').click()                              # nothing else in view: no row
    page.wait_for_selector("#dlg[open]")
    assert "Also in view" not in page.locator("#d-kv").inner_text()


def test_replayed_verdict_is_tagged_on_the_card_and_in_the_dialog(server, page):
    _, url = server
    page.goto(url + "/#events")
    page.wait_for_selector(".ev")
    page.wait_for_selector('.ev[data-id="e3"]')
    assert page.locator('.ev[data-id="e3"] .pill.replayed').count() == 1
    assert page.locator('.ev[data-id="e1"] .pill.replayed').count() == 0
    page.locator('.ev[data-id="e3"]').click()
    page.wait_for_selector("#dlg[open]")
    assert page.locator("#d-pills .pill.replayed").count() == 1
    assert "replayed (no live call)" in page.locator("#d-kv").inner_text()


def test_review_mark_saves(server, page):
    c, url = server
    page.goto(url + "/#events")
    page.wait_for_selector(".ev")
    page.locator(".ev").first.click()
    page.click('[data-mark="correct"]')
    page.wait_for_function("document.querySelector('#d-saved').textContent.includes('Saved')")
    assert any(json.loads(v)["mark"] == "correct" for _, v in c.kv.puts)


def test_cameras_rename_and_what_happened(server, page):
    c, url = server
    page.goto(url + "/#cameras")
    page.wait_for_selector(".cam")
    assert "Parking area" in page.locator("#cam-grid").inner_text()
    tile = page.locator(".cam", has_text="hik-2386")
    assert not tile.locator(".rename-form").is_visible()                  # hidden until Rename is clicked
    tile.locator("button.rename").click()
    assert tile.locator(".rename-form").is_visible()
    tile.locator(".rename-form input").fill("Front door")
    tile.locator(".rename-form button[type=submit]").click()
    page.wait_for_function("document.querySelector('#cam-grid').innerText.includes('Front door')")
    assert c.names.get("home.hik-2386") == "Front door"
    page.locator(".cam", has_text="Front door").get_by_role("button", name="What happened").click()
    page.wait_for_selector("#dbg-dlg[open] #dbg-table tr")


def test_battery_camera_shows_asleep_not_down_and_can_be_woken(server, page):
    c, url = server
    import urllib.request
    cams = {x["camera"]: x for x in json.loads(urllib.request.urlopen(url + "/api/cameras").read())["cameras"]}
    assert cams["argus-gate"]["mode"] == "wake" and cams["argus-gate"]["wake"]["next_wake"]
    assert "mode" not in cams["hik-2386"]                                   # always-on cameras are unchanged
    page.goto(url + "/#cameras")
    tile = page.locator(".cam", has_text="argus-gate")
    tile.wait_for()
    assert tile.locator(".pill", has_text="asleep").count() == 1
    assert tile.locator(".pill.alert").count() == 0                         # asleep is not a fault
    line = tile.locator(".wake-line").inner_text()
    assert "Battery camera" in line and "last look" in line and "(motion)" in line and "next" in line
    page.wait_for_function("document.querySelector('.cam .live') && "
                           "[...document.querySelectorAll('.cam')].some(t => t.innerText.includes('next look in'))")
    tile.locator(".live").click()
    page.wait_for_selector("#live-dlg[open] #live-wake-row", state="visible")
    assert "sleeps between looks" in page.locator("#live-wake").inner_text()
    page.locator("#live-wake-btn").click()
    page.wait_for_function("document.querySelector('#live-wake').innerText.includes('Waking the camera')")
    assert "edge.wake.home.argus-gate" in c.nc.requests
    page.locator("#live-close").click()
    tile = page.locator(".cam", has_text="hik-2386")                       # an ordinary camera has no wake row
    tile.locator(".live").click()
    page.wait_for_selector("#live-dlg[open]")
    assert page.locator("#live-wake-row").is_hidden()


def test_analytics_cloud_switch_and_cost(server, page):
    c, url = server
    page.goto(url + "/#analytics")
    page.wait_for_selector("#a-stats .stat")
    page.wait_for_selector("#a-cost-stats .stat")
    assert "Per detection" in page.locator("#a-cost-stats").inner_text()
    assert "Edge right" in page.locator("#a-cmp").inner_text()
    page.wait_for_function("document.querySelector('#c-status').textContent.length > 0")
    page.uncheck("#c-on")
    page.fill("#c-pct", "10")
    page.on("dialog", lambda d: d.accept())
    page.click("#c-save")
    page.wait_for_function("document.querySelector('#c-msg').textContent.length > 0")
    saved = json.loads(c.vkv.data["cloud"])
    assert saved == {"enabled": False, "sample_pct": 10.0}


def test_rules_storage_health_tabs_render(server, page):
    _, url = server
    page.goto(url + "/")
    page.wait_for_selector(".ev")
    for tab, sel in (("rules", "#rule-list"), ("health", "#h-cams")):
        page.click(f'nav button[data-tab="{tab}"]')
        page.wait_for_selector(f"section#{tab}:not([hidden])")
        page.wait_for_timeout(300)
        assert page.locator(sel).count() == 1
    assert page.locator('nav button[data-tab="storage"]').count() == 0    # storage lives in Health now
    page.wait_for_function("document.querySelector('#st-table').textContent.includes('DETECT')")
    page.wait_for_function("document.querySelector('#h-seen').textContent.includes('Parking area')")
    seen = page.locator("#h-seen").inner_text()
    assert "streaming" in seen and "no heartbeat" in seen                 # a live camera and one gone quiet
    assert seen.index("no heartbeat") < seen.index("streaming")          # problems first
    assert "1 of 2 streaming" in page.locator("#h-seen-sum").inner_text()
    perf = page.locator("#h-perf").inner_text()             # what the edge box does and what it costs
    assert "raspi" in perf and "39.5" in perf and "2.5" in perf and "25%" in perf and "1.8 of 4" in perf and "678 MB" in perf
    assert "2 cameras streaming, 40 frames a second" in page.locator("#h-perf-sum").inner_text()
    assert "2 of 3 (1 asleep)" in perf                    # the battery camera: counted, left out of the motion average
    page.goto(url + "/#storage")                                          # old links land on Health
    page.wait_for_selector("section#health:not([hidden])")


def test_health_performance_charts(server, page):
    _, url = server
    page.goto(url + "/#health")
    page.wait_for_selector("section#health:not([hidden])")
    page.wait_for_selector("#pf-charts .chart svg path")
    ids = page.eval_on_selector_all("#pf-charts .chart", "els => els.map(e => e.id)")
    assert ids == ["pf-conc", "pf-model", "pf-time", "pf-rate", "pf-queue", "pf-events", "pf-cpu", "pf-mem", "pf-net", "pf-disk"]
    v = page.locator("#pf-verdict").inner_text()
    assert re.search(r"Model busy 9\d%", v) and "bottleneck" in v and "4 of 4 slots" in v   # 10-minute mean
    assert "4 slots" in page.locator("#pf-conc").inner_text()           # the slot count drawn as a reference line
    assert "Events 6" in page.locator("#pf-events").inner_text()        # 3 a heartbeat every 30 s
    box = page.locator("#pf-conc svg").bounding_box()
    page.mouse.move(box["x"] + box["width"] * 0.9, box["y"] + box["height"] / 2)
    page.wait_for_selector("#pf-conc .tip:not([hidden])")
    assert "Peak: 4" in page.locator("#pf-conc .tip").inner_text()
    page.select_option("#pf-range", "1")
    page.wait_for_selector("#pf-charts .chart svg path")


def test_phone_width_has_no_horizontal_scroll(server, page):
    _, url = server
    page.set_viewport_size({"width": 400, "height": 860})
    page.goto(url + "/")
    for tab in ("events", "cameras", "analytics"):
        page.click(f'nav button[data-tab="{tab}"]')
        page.wait_for_timeout(500)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), tab


def test_events_page_picks_up_new_events_live(server, page):
    c, url = server
    page.goto(url + "/#events")
    page.wait_for_selector(".ev")
    n = page.locator(".ev").count()
    now = time.time()
    c.index.add("events.verified.home.hik-2386", {
        "event_id": "live-1", "site": "home", "camera": "hik-2386",
        "ts": dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat(), "real": True, "status": "verified",
        "claim": {"label": "person", "confidence": 0.8, "bbox": [0.2, 0.2, 0.3, 0.6]},
        "verdict": {"real": True, "label": "person", "confidence": 0.9, "description": "someone at the door"},
        "model": "test/model", "cost": 0.0001, "mode": "cloud"})
    page.evaluate("pollEvents()")                     # what the 15 s timer does
    page.wait_for_function(f"document.querySelectorAll('.ev').length === {n + 1}")
    assert page.locator(".ev").first.get_attribute("data-id") == "live-1"
    assert "live, updated" in page.locator("#ev-live").inner_text()


# ---- reviewer role on an edge's own NATS (deploy/k8s-site.yaml)

def test_reviewer_sees_events_of_its_site_only_and_can_mark(site_server, page):
    c, url = site_server
    page.goto(url + "/#events")
    page.wait_for_selector(".ev")
    assert page.locator(".ev").count() == 2                               # the other site's event isn't shown
    assert page.locator("#role-badge").is_visible()
    assert "Edge only" in page.locator("#ev-grid").inner_text()
    page.locator(".ev", has_text="Parking area").click()
    page.wait_for_selector("#dlg[open]")
    assert "edge detector only" in page.locator("#d-kv").inner_text()
    page.fill("#d-note", "the neighbour's car")
    page.click('[data-mark="false_alarm"]')
    page.wait_for_function("document.querySelector('#d-saved').textContent.includes('Saved')")
    assert json.loads(c.kv.data["d1"]) | {"at": ""} == {"mark": "false_alarm", "note": "the neighbour's car", "tags": [], "at": ""}


def test_reviewer_ui_hides_every_change_control(site_server, page):
    c, url = site_server
    page.goto(url + "/#cameras")
    page.wait_for_selector(".cam")
    assert "far-cam" not in page.locator("#cam-grid").inner_text()
    assert page.locator("button.rename").count() == 3 and not page.locator("button.rename").first.is_visible()
    assert not page.locator("button.remove").first.is_visible()          # no Remove either
    assert not page.locator("#cam-removed-wrap").is_visible()
    page.click('nav button[data-tab="rules"]')
    page.wait_for_selector("section#rules:not([hidden])")
    assert not page.locator("#rule-add").is_visible() and not page.locator("#rule-save").is_visible()
    assert page.locator("#rules-ro").is_visible()
    assert all(page.locator("#rule-list input").evaluate_all("els => els.map(e => e.disabled)"))
    page.click('nav button[data-tab="analytics"]')
    page.wait_for_selector("#a-stats .stat")
    assert not page.locator("#cloud-card").is_visible()                  # no cvkit-verify here: no cloud switch
    page.click('nav button[data-tab="health"]')
    page.wait_for_selector("#h-cams tr", state="attached")
    assert not page.locator("#h-leafs-wrap").is_visible()


def test_reviewer_api_refuses_every_other_write(site_server):
    import urllib.error
    import urllib.request
    c, url = site_server
    writes = [("PUT", "/api/rules", {"rules": [], "revision": 0}), ("PUT", "/api/cloud", {"enabled": False}),
              ("PUT", "/api/cameras/home/hik-2386/name", {"name": "x"}), ("POST", "/api/devices", {"token": "t" * 30}),
              ("DELETE", "/api/devices/" + "0" * 40, None), ("POST", "/api/devices/test", {}),
              ("POST", "/api/events/d1/anything", {}), ("PATCH", "/api/events/d1/review", {"mark": "correct"}),
              ("POST", "/api/wake/home/argus-gate", {}),
              ("POST", "/api/events/d1/subject", {"name": "x", "bbox": [0.1, 0.1, 0.5, 0.5], "ignore": True}),
              ("PUT", "/api/subjects/home/x", {"ignore": True}), ("DELETE", "/api/subjects/home/x", None)]
    for method, path, body in writes:
        req = urllib.request.Request(url + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as ex:
            urllib.request.urlopen(req, timeout=5)
        assert ex.value.code == 403, (method, path, ex.value.code)
    assert "home.hik-2386" not in c.names_kv.data and not c.names_kv.puts
    me = json.loads(urllib.request.urlopen(url + "/api/me", timeout=5).read())
    assert me == {"role": "reviewer", "sites": ["home"], "events_from": "detect", "cloud": False, "leafs": False,
                  "auth": "none", "user": None, "admin": False, "zoom": True}
    with pytest.raises(urllib.error.HTTPError) as ex:                    # the other site's camera isn't reachable
        urllib.request.urlopen(url + "/api/live/other/far-cam", timeout=5)
    assert ex.value.code == 404


# ---- viewer role: the public demo

def test_viewer_sees_events_but_no_review_zoom_or_change_controls(demo_server, page):
    c, url = demo_server
    page.goto(url + "/#events")
    page.wait_for_selector(".ev")
    assert page.locator(".ev").count() == 2                               # its site only
    assert page.locator("#role-badge").inner_text().lower() == "read only"
    assert not page.locator("#f-review").is_visible()
    page.locator(".ev", has_text="Parking area").click()
    page.wait_for_selector("#dlg[open]")
    assert page.locator("#d-debug").is_visible()                          # "what happened" stays: it's the point
    assert not page.locator("#d-zoom").is_visible()
    assert not page.locator('[data-mark="false_alarm"]').is_visible() and not page.locator("#d-note").is_visible()
    page.keyboard.press("Escape")
    page.click('nav button[data-tab="cameras"]')
    page.wait_for_selector(".cam")
    assert not page.locator("button.rename").first.is_visible()
    assert not page.locator(".rename-form").first.is_visible()           # its Save/Cancel form too
    page.click('nav button[data-tab="rules"]')
    page.wait_for_selector("section#rules:not([hidden])")
    assert not page.locator("#rule-save").is_visible() and "read-only" in page.locator("#rules-ro").inner_text()
    page.click('nav button[data-tab="health"]')
    page.wait_for_selector("section#health:not([hidden])")
    assert not page.locator("#st-refresh").is_visible()
    assert not c.kv.puts and not c.names_kv.puts


def test_viewer_api_refuses_every_write_and_private_reads(demo_server):
    import urllib.error
    import urllib.request
    c, url = demo_server
    calls = [("POST", "/api/events/d1/review", {"mark": "correct", "note": "x"}),
             ("POST", "/api/events/d1/review", {"mark": ""}),
             ("PUT", "/api/rules", {"rules": [], "revision": 0}), ("PUT", "/api/cloud", {"enabled": True}),
             ("PUT", "/api/cameras/home/hik-2386/name", {"name": "x"}), ("POST", "/api/devices", {"token": "t" * 30}),
             ("DELETE", "/api/devices/" + "0" * 40, None), ("POST", "/api/devices/test", {}),
             ("GET", "/api/devices", None), ("GET", "/api/snapshot/d1/zoom", None),
             ("POST", "/api/wake/home/argus-gate", {}),
             ("POST", "/api/events/d1/subject", {"name": "x", "bbox": [0.1, 0.1, 0.5, 0.5], "ignore": True}),
             ("PUT", "/api/subjects/home/x", {"ignore": True}), ("GET", "/api/subjects", None)]
    for method, path, body in calls:
        req = urllib.request.Request(url + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as ex:
            urllib.request.urlopen(req, timeout=5)
        assert ex.value.code == 403, (method, path, ex.value.code)
    assert not c.kv.puts and not c.names_kv.puts and not c.push_kv.puts
    for path in ("/api/events", "/api/facets", "/api/cameras", "/api/analytics", "/api/rules", "/api/storage?refresh=1"):
        assert urllib.request.urlopen(url + path, timeout=5).status == 200, path
    me = json.loads(urllib.request.urlopen(url + "/api/me", timeout=5).read())
    assert me["role"] == "viewer" and me["sites"] == ["home"]


def test_owner_ui_shows_change_controls(server, page):
    _, url = server
    page.goto(url + "/#rules")
    page.wait_for_selector("section#rules:not([hidden])")
    assert page.locator("#rule-save").is_visible() and not page.locator("#role-badge").is_visible()


def test_owner_admin_tab_lists_sites_and_previews_files(server, page):
    _, url = server
    page.goto(url + "/#admin")
    page.wait_for_selector("section#admin:not([hidden]) #adm-sites tr:nth-child(2)")
    assert "home" in page.locator("#adm-sites").inner_text()
    assert not page.locator("#signout").is_visible()                     # no sign-in on this console
    assert not page.locator("#adm-form").is_visible()                     # each section is its own tab
    page.click('.subtabs [data-adm="add"]')
    assert not page.locator("#adm-sites").is_visible()
    page.fill("input[name=name]", "site-b")
    page.fill("input[name=cidrs]", "10.0.20.0/24")
    page.click("#adm-preview")
    page.wait_for_selector("#adm-gen pre")
    text = page.locator("#adm-gen").inner_text()
    assert 'site = "site-b"' in text and "urls: [$LEAF_URL]" in text and "NATS_ARGS" in text
    page.fill("textarea[name=cameras]", "gate rtsp://admin:secret@10.0.20.11/x")
    page.fill("input[name=cidrs]", "")
    page.click("#adm-preview")
    page.wait_for_function("document.querySelector('#adm-msg').textContent.includes('cameras.env')")


def test_owner_edits_detection_labels_for_one_camera(server, page):
    from test_sites import RevKV
    c, url = server
    kv = RevKV()

    async def labels_kv(site):
        return kv
    c.labels_kv = labels_kv
    page.goto(url + "/#admin")
    page.click('.subtabs [data-adm="labels"]')
    page.wait_for_selector("#lab-table tr:nth-child(3)")
    assert "Whole site" in page.locator("#lab-table").inner_text() and "tapo-parking" in page.locator("#lab-table").inner_text()
    page.click('[data-lab="tapo-parking"]')
    page.wait_for_selector(".lab-ed")
    for lab in ("car", "truck", "bus", "motorcycle", "bicycle", "dog", "cat"):
        page.uncheck(f'.lab-ed [data-c="{lab}"]')
    page.check('.lab-ed [data-c="person"]')
    page.fill("#lab-mc", "0.7")
    page.click("#lab-save")
    page.wait_for_function("document.querySelector('#lab-msg').textContent.startsWith('Saved')")
    import json as _j
    assert _j.loads(kv.data["home.tapo-parking"][0]) | {"updated": 0} == {"labels": ["person"], "min_confidence": 0.7, "updated": 0}
    assert "own list" in page.locator("#lab-table").inner_text()


def test_reviewer_has_no_admin_tab(site_server, page):
    _, url = site_server
    page.goto(url + "/#admin")
    page.wait_for_selector("section#events:not([hidden])")               # falls back to Events
    assert not page.locator('nav button[data-tab="admin"]').is_visible()


def test_api_urls_are_relative_so_the_console_works_under_a_path():
    # The demo is served at https://<host>/cvkit-demo/ behind a strip-prefix proxy: an absolute "/api/..." would
    # escape the prefix and hit the proxy host instead of the console.
    import re
    from pathlib import Path
    html = (Path(__file__).parents[1] / "cvkit_verify" / "console.html").read_text()
    assert not re.findall(r"[\"'`]/api/", html)


def test_clip_player_steps_frames_jogs_and_zooms_a_region(server, page):
    if not CLIP["mp4"]:
        pytest.skip("needs ffmpeg to make a test clip")
    _, url = server
    page.goto(url + "/#events")
    page.wait_for_selector(".ev")
    page.locator('.ev[data-id="e2"]').click()                           # e2 has a clip
    page.wait_for_selector("#dlg[open]")
    page.click("#d-clip")
    page.wait_for_selector("#pbar:not([hidden])")
    page.wait_for_function("document.querySelector('#p-time').textContent.includes('/30')")   # frame table loaded
    if page.evaluate("document.querySelector('#d-video').error !== null"):
        pytest.skip("this Chromium build can't decode H.264")
    page.wait_for_function("document.querySelector('#d-video').readyState >= 2")
    assert page.locator("#p-track .tick").count() == 3                     # keyframes at 0, 1, 2 s
    assert page.locator("#p-track .ev").count() == 1                       # where the detection was
    page.click("#p-ev")                                                    # jump to the detection: frame 16 (1.5 s)
    page.wait_for_function("document.querySelector('#p-time').textContent.includes('frame 16/30')")
    page.click("#p-ffwd")
    page.wait_for_function("document.querySelector('#p-time').textContent.includes('frame 17/30')")
    page.keyboard.press(",")
    page.keyboard.press(",")
    page.wait_for_function("document.querySelector('#p-time').textContent.includes('frame 15/30')")
    page.keyboard.press("]")                                               # next keyframe
    page.wait_for_function("document.querySelector('#p-time').textContent.includes('frame 21/30 (key)')")
    jog = page.locator("#p-jog").bounding_box()                            # 24 px of jog to the left = 3 frames back
    page.mouse.move(jog["x"] + 100, jog["y"] + 15)
    page.mouse.down()
    for dx in range(4, 28, 4):
        page.mouse.move(jog["x"] + 100 - dx, jog["y"] + 15)
    page.mouse.up()
    page.wait_for_function("document.querySelector('#p-time').textContent.includes('frame 18/30')")
    assert page.evaluate("document.querySelector('#d-video').paused")
    page.click("#p-zoom")                                                  # drag a box on the paused frame
    page.wait_for_selector("#p-sel:not([hidden])")
    v = page.locator("#d-video").bounding_box()
    page.mouse.move(v["x"] + v["width"] * 0.2, v["y"] + v["height"] * 0.2)
    page.mouse.down()
    page.mouse.move(v["x"] + v["width"] * 0.4, v["y"] + v["height"] * 0.5, steps=4)
    page.mouse.up()
    page.wait_for_selector("#d-zoomed[open]")
    page.wait_for_function("document.querySelector('#d-zoom-sr-cap').textContent.includes('x4')")   # Lanczos here
    assert "camera pixels" in page.locator("#d-zoom-note").inner_text()
    w = page.evaluate("document.querySelector('#d-zoom-img').naturalWidth")
    box_w = page.evaluate("document.querySelector('#d-zoom-box').naturalWidth")
    assert 100 < box_w < 160 and w == box_w * 4                            # ~128 camera px, enlarged 4x
    r = page.evaluate("""async () => { const r = await fetch('api/events/e2/clip', {headers: {Range: 'bytes=100-199'}});
      return [r.status, r.headers.get('Content-Range'), (await r.arrayBuffer()).byteLength]; }""")
    assert r[0] == 206 and r[1].startswith("bytes 100-199/") and r[2] == 100   # seekable: the browser can fetch any part


@pytest.mark.parametrize("player", ["native", "hls.js"])
def test_clip_plays_as_hls_with_a_quality_choice_then_steps_frames_from_the_mp4(server, page, player):
    if not HLS["meta"]:
        pytest.skip("needs ffmpeg to make a test clip")
    import tempfile
    from cvkit_verify import clipstore
    c, url = server
    c.nc.asked.clear()
    c.clips.cache = clipstore.DiskCache(tempfile.mkdtemp(prefix="cvkit-ui-clips-"), 10**9)   # cold, as for a new clip
    if player == "hls.js":    # a browser without native HLS (Chrome before it had it, Firefox): the vendored hls.js
        page.add_init_script("""(() => { const can = HTMLMediaElement.prototype.canPlayType;
          HTMLMediaElement.prototype.canPlayType = function (t) { return /mpegurl/i.test(t) ? "" : can.call(this, t); }; })()""")
    elif not page.evaluate("document.createElement('video').canPlayType('application/vnd.apple.mpegurl')"):
        pytest.skip("this browser has no native HLS")
    page.goto(url + "/#events")
    page.wait_for_selector(".ev")
    page.locator('.ev[data-id="e1"]').click()                           # e1's clip has HLS
    page.wait_for_selector("#dlg[open]")
    page.click("#d-clip")
    page.wait_for_selector("#p-q:not([hidden])")
    assert page.locator("#p-q option").all_inner_texts()[:1] == ["Auto"] or \
        page.locator("#p-q option").all_inner_texts()[0].startswith("Auto")
    assert page.locator("#p-q option").all_inner_texts()[1:] == ["360p", "720p (full)"]
    if page.evaluate("!(window.MediaSource && MediaSource.isTypeSupported('video/mp4; codecs=\"avc1.64001f\"'))"):
        pytest.skip("this Chromium build can't play H.264 through MSE")
    page.wait_for_function("document.querySelector('#d-video').readyState >= 2", timeout=20000)
    src = page.evaluate("document.querySelector('#d-video').currentSrc")
    if player == "hls.js":
        assert page.evaluate("!!window.Hls") and src.startswith("blob:")    # loaded on first use, plays through MSE
    else:
        assert src.endswith("/api/events/e1/hls/master.m3u8")
    assert any(f.endswith("sub/seg00000.m4s") for f in c.nc.asked)       # started on the sub-stream
    assert not any(f.endswith(".mp4") and "/c.hls/" not in f for f in c.nc.asked)   # not the whole MP4
    page.select_option("#p-q", "1")                                       # Full
    page.wait_for_function("document.querySelector('#d-video').readyState >= 2")
    page.wait_for_function("document.querySelector('#d-video').videoHeight === 720", timeout=20000)
    page.click("#p-ffwd")                                                 # a frame step switches to the MP4
    page.wait_for_function("document.querySelector('#p-time').textContent.includes('/30')", timeout=20000)
    assert page.locator("#p-q").is_hidden()
    assert page.locator("#p-track .ev").count() == 1


def test_a_drag_that_ends_on_the_backdrop_does_not_close_the_dialog(server, page):
    _, url = server
    page.goto(url + "/#events")
    page.wait_for_selector(".ev")
    page.locator(".ev").first.click()
    page.wait_for_selector("#dlg[open]")
    # press inside the dialog, let go over its backdrop: some browsers then send the click to the dialog itself
    page.evaluate("""() => { const d = document.querySelector('#dlg');
      document.querySelector('#d-img').dispatchEvent(new PointerEvent('pointerdown', {bubbles: true}));
      d.dispatchEvent(new MouseEvent('click', {bubbles: true})); }""")
    assert page.locator("#dlg[open]").count() == 1
    page.evaluate("""() => { const d = document.querySelector('#dlg');      // a real backdrop click still closes it
      d.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true})); d.dispatchEvent(new MouseEvent('click', {bubbles: true})); }""")
    page.wait_for_selector("#dlg:not([open])", state="attached")


def test_guard_view_cameras_and_latest_events(server, page):
    _, url = server
    page.goto(url + "/#guard")
    page.wait_for_selector("section#guard:not([hidden])")
    page.select_option("#g-mode", "cams")
    page.wait_for_timeout(500)
    assert page.locator("#g-n-wrap").is_hidden()
    page.select_option("#g-mode", "events")                               # the latest events instead of live cameras
    page.wait_for_selector("#g-n-wrap:not([hidden])")
    page.select_option("#g-which", "all")
    page.wait_for_function("document.querySelectorAll('#g-wall .gtile').length >= 4")
    ts = page.evaluate("[...document.querySelectorAll('#g-wall .gtile')].map(t => t.dataset.ts)")
    assert ts == sorted(ts, reverse=True)                                 # newest first
    n_all = len(ts)
    first = page.locator("#g-wall .gtile").first
    assert first.locator("img").get_attribute("src").startswith("api/snapshot/")
    page.select_option("#g-which", "real")                                # rejected and Hailo-only drop out
    page.wait_for_function(f"document.querySelectorAll('#g-wall .gtile').length === {n_all - 2}")
    first.click()                                                         # opens the event
    page.wait_for_selector("#dlg[open]")
    page.evaluate("localStorage.clear()")


def test_analytics_shows_what_was_seen(server, page):
    c, url = server
    a = c.analytics(days=1)
    assert sum(a["seen"]["person"]) >= 1 and sum(a["seen"]["vehicle"]) >= 1    # model's labels: person, vehicle
    assert "truck" not in a["seen"]                                         # the rejected truck isn't counted
    page.goto(url + "/#analytics")
    page.wait_for_function("document.querySelector('#a-seen h3') && document.querySelector('#a-seen').textContent.includes('Person (')")
    assert "What was seen" in page.locator("#a-seen h3").inner_text()


def test_owner_tags_an_event_and_names_a_known_subject(server, page, monkeypatch):
    import io
    from PIL import Image
    c, url = server
    buf = io.BytesIO()
    Image.new("RGB", (320, 180), (90, 60, 30)).save(buf, "JPEG")
    jpeg = buf.getvalue()

    async def snapshot(eid):
        return jpeg
    c.snapshot = snapshot
    c.subjects_kv = FakeKV()
    page.goto(url + "/#events")
    page.wait_for_selector(".ev")
    page.locator(".ev", has_text="Parking area").first.click()
    page.wait_for_selector("#dlg[open]")
    page.fill("#d-tag", "delivery")
    page.press("#d-tag", "Enter")
    page.wait_for_function("document.querySelector('#d-tags').textContent.includes('delivery')")
    eid = next(k for k, v in c.reviews.items() if "delivery" in v.get("tags", []))
    page.fill("#d-subj", "Red ute")
    page.select_option("#d-subj-kind", "vehicle")
    page.fill("#d-subj-desc", "red tray-back ute")
    page.click("#d-subj-save")
    page.wait_for_function("document.querySelector('#d-saved').textContent.startsWith('Saved as Red ute')")
    s = c.subjects["home.red-ute"]
    assert s["kind"] == "vehicle" and s["description"] == "red tray-back ute" and len(s["refs"]) == 1
    assert c.reviews[eid]["tags"] == ["delivery", "Red ute"]
    # it's listed under Admin > Known subjects, with its picture, and the tag filter finds its event
    page.keyboard.press("Escape")
    page.click('nav button[data-tab="admin"]')
    page.click('.subtabs [data-adm="subjects"]')
    page.wait_for_selector('#subj-list .subj[data-slug="red-ute"] img')
    page.click('#subj-list .subj[data-slug="red-ute"] [data-find-subj]')
    page.wait_for_selector("section#events:not([hidden])")
    assert page.locator("#f-tag").input_value() == "Red ute"
    page.wait_for_function("document.querySelectorAll('.ev').length === 1")


def test_plain_english_rule_draft_fills_the_editor_unsaved(server, page, monkeypatch):
    from cvkit_verify import ruletools
    c, url = server
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")

    def fake_draft(key, model, text, rules, ctx, **k):
        new, out = ruletools.apply(rules, "add_rule", {"name": "possum at night", "labels": ["animal"],
                                                        "hours": "19:00-06:30", "watch_for": "a possum"}, ctx)
        return {"rules": new, "changes": [out], "reply": "Added a rule for possums at night.", "cost": 0.0001, "seconds": 1.0}
    monkeypatch.setattr(ruletools, "draft", fake_draft)
    before = dict(c.vkv.data)
    page.goto(url + "/#rules")
    page.wait_for_selector("section#rules:not([hidden]) #assist-text")
    page.fill("#assist-text", "tell me when a possum is around at night")
    page.click("#assist-go")
    page.wait_for_function("document.querySelector('#assist-msg').textContent.includes('Not saved yet')")
    assert page.locator('#rule-list [data-k="watch_for"]').last.input_value() == "a possum"
    assert c.vkv.data == before                                          # nothing saved until Save rules


# ---- watch phrases and known regulars (whitelist by drawing a box)

def _snap(w=960, h=540):
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (90, 60, 30)).save(buf, "JPEG")
    return buf.getvalue()


def test_owner_draws_a_box_round_a_regular_and_sets_dont_alert(server, page):
    import base64
    import io
    from PIL import Image
    c, url = server
    jpeg = _snap()

    async def snapshot(eid):
        return jpeg
    c.snapshot = snapshot
    c.subjects_kv = FakeKV()
    page.goto(url + "/#events")
    page.wait_for_selector(".ev")
    page.locator(".ev", has_text="Parking area").first.click()
    page.wait_for_selector("#dlg[open]")
    page.wait_for_function("document.querySelector('#d-img').complete && document.querySelector('#d-img').naturalWidth > 0")
    page.click("#d-draw-go")
    assert page.locator("#d-draw").is_visible() and not page.locator("#d-clip").is_visible()
    b = page.locator("#d-img").bounding_box()
    page.mouse.move(b["x"] + b["width"] * 0.25, b["y"] + b["height"] * 0.5)
    page.mouse.down()
    page.mouse.move(b["x"] + b["width"] * 0.5, b["y"] + b["height"] * 0.6, steps=4)
    page.mouse.move(b["x"] + b["width"] * 0.75, b["y"] + b["height"] * 0.75, steps=4)
    page.mouse.up()
    assert page.locator("#d-draw-box").is_visible() and not page.locator("#d-draw").is_visible()
    assert "Your box" in page.locator("#d-draw-note").inner_text()
    page.fill("#d-subj", "Our car")
    page.select_option("#d-subj-kind", "vehicle")
    page.check("#d-subj-ignore")
    page.click("#d-subj-save")
    page.wait_for_function("document.querySelector('#d-saved').textContent.startsWith('Saved as Our car')")
    assert "won't alert" in page.locator("#d-saved").inner_text()
    s = c.subjects["home.our-car"]
    assert s["ignore"] is True and s["kind"] == "vehicle" and len(s["refs"]) == 1
    w, h = Image.open(io.BytesIO(base64.b64decode(s["refs"][0]["jpeg_b64"]))).size
    assert w / h > 1.6          # the drawn box (wide: 480x135 px), not the detector's (288x270)
    assert not page.locator("#d-draw-box").is_visible()
    # another event, another picture of the same regular (by night, from the other camera): ignore stays on
    page.keyboard.press("Escape")
    page.locator('.ev[data-id="e2"]').click()
    page.wait_for_selector("#dlg[open]")
    page.wait_for_function("document.querySelectorAll('#subj-names option').length > 0")
    page.fill("#d-subj", "our car")
    page.click("#d-subj-save")
    page.wait_for_function("document.querySelector('#d-saved').textContent.includes('2 pictures')")
    assert c.subjects["home.our-car"]["ignore"] is True and len(c.subjects["home.our-car"]["refs"]) == 2
    # Admin > Known subjects shows it as "no alerts" and can turn that off
    page.keyboard.press("Escape")
    page.click('nav button[data-tab="admin"]')
    page.click('.subtabs [data-adm="subjects"]')
    card = page.locator('#subj-list .subj[data-slug="our-car"]')
    card.wait_for()
    assert "no alerts" in card.inner_text() and card.locator('[data-f="ignore"]').is_checked()
    card.locator('[data-f="ignore"]').uncheck()
    card.locator("[data-save-subj]").click()
    page.wait_for_function("document.querySelector('#subj-msg').textContent.startsWith('Saved')")
    assert c.subjects["home.our-car"]["ignore"] is False


def test_drawn_box_is_checked_by_the_api(server):
    import urllib.error
    import urllib.request
    c, url = server

    async def snapshot(eid):
        return _snap()
    c.snapshot = snapshot
    c.subjects_kv = FakeKV()
    req = urllib.request.Request(url + "/api/events/e1/subject", method="POST", headers={"Content-Type": "application/json"},
                                 data=json.dumps({"name": "Tiny", "bbox": [0.5, 0.5, 0.502, 0.6]}).encode())
    with pytest.raises(urllib.error.HTTPError) as ex:
        urllib.request.urlopen(req, timeout=5)
    assert ex.value.code == 400 and "too small" in ex.value.read().decode()
    assert "home.tiny" not in c.subjects


def test_owner_boxes_a_frame_of_the_clip_as_a_known_subject(server, page):
    import base64
    import io
    from PIL import Image
    if not CLIP["mp4"]:
        pytest.skip("needs ffmpeg to make a test clip")
    c, url = server
    c.subjects_kv = FakeKV()
    page.goto(url + "/#events")
    page.wait_for_selector(".ev")
    page.locator('.ev[data-id="e2"]').click()                           # e2 has a clip
    page.wait_for_selector("#dlg[open]")
    page.click("#d-clip")
    page.wait_for_selector("#pbar:not([hidden])")
    page.wait_for_function("document.querySelector('#p-time').textContent.includes('/30')")
    if page.evaluate("document.querySelector('#d-video').error !== null"):
        pytest.skip("this Chromium build can't decode H.264")
    page.wait_for_function("document.querySelector('#d-video').readyState >= 2")
    page.click("#p-ev")                                                    # the detection's frame, then two on
    page.wait_for_function("document.querySelector('#p-time').textContent.includes('frame 16/30')")
    page.keyboard.press(".")
    page.keyboard.press(".")
    page.wait_for_function("document.querySelector('#p-time').textContent.includes('frame 18/30')")
    page.keyboard.press("b")                                               # Box this frame
    page.wait_for_selector("#p-sel:not([hidden])")
    v = page.locator("#d-video").bounding_box()
    page.mouse.move(v["x"] + v["width"] * 0.1, v["y"] + v["height"] * 0.2)
    page.mouse.down()
    page.mouse.move(v["x"] + v["width"] * 0.6, v["y"] + v["height"] * 0.5, steps=4)
    page.mouse.up()
    page.wait_for_selector("#d-frame-crop:not([hidden])")
    pw.expect(page.locator("#d-zoomed")).to_be_hidden()                    # not the super-resolution zoom
    note = page.locator("#d-draw-note").inner_text()
    assert "from the clip" in note and "frame 18" in note
    page.fill("#d-subj", "Courier van")
    page.select_option("#d-subj-kind", "vehicle")
    page.click("#d-subj-save")
    page.wait_for_function("document.querySelector('#d-saved').textContent.startsWith('Saved as Courier van')")
    s = c.subjects["home.courier-van"]
    assert len(s["refs"]) == 1 and s["refs"][0]["event_id"] == "e2" and 1.6 < s["refs"][0]["frame_s"] < 1.9
    w, h = Image.open(io.BytesIO(base64.b64decode(s["refs"][0]["jpeg_b64"]))).size
    assert 2.6 < w / h < 3.3                    # the box drawn on the 16:9 frame (half wide, 30% high), not the snapshot
    pw.expect(page.locator("#d-frame-crop")).to_be_hidden()                # cleared once saved
    # another frame of the same clip adds a second picture rather than replacing the first
    page.keyboard.press(",")
    page.wait_for_function("document.querySelector('#p-time').textContent.includes('frame 17/30')")
    page.click("#p-subj")
    page.locator("#d-video").scroll_into_view_if_needed()                  # saving scrolled the dialog down to the name box
    v = page.locator("#d-video").bounding_box()
    page.mouse.move(v["x"] + v["width"] * 0.3, v["y"] + v["height"] * 0.3)
    page.mouse.down()
    page.mouse.move(v["x"] + v["width"] * 0.5, v["y"] + v["height"] * 0.7, steps=4)
    page.mouse.up()
    page.wait_for_selector("#d-frame-crop:not([hidden])")
    page.fill("#d-subj", "courier van")
    page.click("#d-subj-save")
    page.wait_for_function("document.querySelector('#d-saved').textContent.includes('2 pictures')")
    assert [r.get("frame_s") is not None for r in c.subjects["home.courier-van"]["refs"]] == [True, True]


def test_frame_crop_is_checked_by_the_api(server):
    import base64
    import urllib.error
    import urllib.request
    c, url = server
    c.subjects_kv = FakeKV()

    def post(body):
        req = urllib.request.Request(url + "/api/events/e1/subject", method="POST",
                                     headers={"Content-Type": "application/json"}, data=json.dumps(body).encode())
        return urllib.request.urlopen(req, timeout=5)
    for body, why in [({"name": "X", "crop_b64": "not base64!"}, "base64"),
                      ({"name": "X", "crop_b64": base64.b64encode(b"GIF89a....").decode()}, "isn't a JPEG"),
                      ({"name": "X", "crop_b64": base64.b64encode(_snap()).decode(), "frame_s": "soon"}, "")]:
        with pytest.raises(urllib.error.HTTPError) as ex:
            post(body)
        assert ex.value.code == 400 and why in ex.value.read().decode()
    assert "home.x" not in c.subjects
    r = json.load(post({"name": "X", "crop_b64": base64.b64encode(_snap()).decode(), "frame_s": 2.5}))
    assert r["subject"]["refs"] == [{"event_id": "e1", "at": r["subject"]["refs"][0]["at"], "frame_s": 2.5}]


@pytest.fixture(scope="module")
def regular_server():
    c = make_console()
    ts = dt.datetime.now(dt.timezone.utc).isoformat()
    c.index.add("events.verified.home.tapo-parking", {
        "event_id": "s1", "site": "home", "camera": "tapo-parking", "ts": ts, "real": True, "status": "verified",
        "claim": {"label": "car", "confidence": 0.8, "bbox": [0.6, 0.5, 0.9, 0.7]},
        "verdict": {"real": True, "label": "vehicle", "confidence": 0.9, "description": "A teal sedan is parked.",
                    "subject": "Our car", "detail": "teal sedan", "matches": None},
        "suppressed": {"by": "subject", "rule": "vehicle", "subject": "Our car"}, "model": "test/model", "mode": "cloud"})
    c.index.add("events.verified.home.tapo-parking", {
        "event_id": "s2", "site": "home", "camera": "tapo-parking", "ts": ts, "real": True, "status": "verified",
        "claim": {"label": "truck", "confidence": 0.8, "bbox": [0.5, 0.3, 0.6, 0.5]},
        "verdict": {"real": True, "label": "vehicle", "confidence": 0.9, "description": "A white van is parked.",
                    "detail": "white van", "matches": ["a delivery van or courier"], "checks": {"Delivery": True}},
        "suppressed": {"by": "seen", "rule": "Delivery", "since_s": 600}, "model": "test/model", "mode": "cloud"})
    loop, url = serve(c)
    yield c, url
    loop.call_soon_threadsafe(loop.stop)


def test_event_says_when_a_known_regular_was_not_alerted(regular_server, page):
    _, url = regular_server
    page.goto(url + "/#events")
    page.wait_for_selector('.ev[data-id="s1"]')
    assert "not alerted" in page.locator('.ev[data-id="s1"]').inner_text()
    page.locator('.ev[data-id="s1"]').click()
    page.wait_for_selector("#dlg[open]")
    text = page.locator("#d-suppressed").inner_text()
    assert text.startswith("Matched: Our car, not alerted") and "probably" in text and "not face" in text
    assert "not alerted: Our car" in page.locator("#d-pills").inner_text()
    page.keyboard.press("Escape")
    page.locator('.ev[data-id="s2"]').click()
    page.wait_for_selector("#dlg[open]")
    assert "already matched on this camera 10 min before" in page.locator("#d-suppressed").inner_text()
    assert "saw a delivery van or courier" in page.locator("#d-kv").inner_text()
    page.keyboard.press("Escape")
    page.locator('.ev[data-id="e1"]').click()                       # an ordinary event: no such line
    page.wait_for_selector("#dlg[open]")
    assert not page.locator("#d-suppressed").is_visible()


def test_owner_sets_up_a_delivery_watch_rule_with_quiet_time(server, page):
    c, url = server
    page.goto(url + "/#rules")
    page.wait_for_selector("section#rules:not([hidden]) #rule-add")
    page.click("#rule-add")
    card = page.locator("#rule-list .rule").last
    card.locator('[data-k="name"]').fill("Delivery")
    card.locator('[data-label="vehicle"]').check()
    card.locator('[data-k="watch_for"]').fill("a delivery van, courier, or someone dropping off a parcel")
    assert card.locator('[data-k="rearm"]').input_value() == "30"
    card.locator('[data-k="rearm"]').fill("45")
    page.click("#rule-save")
    page.wait_for_function("document.querySelector('#rule-msg').textContent.startsWith('Saved')")
    saved = json.loads(c.vkv.data["rules"])
    r = next(x for x in saved if x["name"] == "Delivery")
    assert r["rearm_s"] == 2700 and r["labels"] == ["person", "vehicle"] and r["watch_for"].startswith("a delivery van")
    assert "Alerts when it arrives" in page.locator("#rule-list .rule").last.inner_text()


def test_owner_suggests_a_camera_name_and_the_description_shows(server, page, monkeypatch):
    from cvkit_verify import describe
    c, url = server
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setattr(describe, "suggest", lambda key, model, jpg, **k: describe.Suggestion(
        model, True, name="Car park entrance", description="Outdoor view of the car park gate; cars come and go.",
        cost=0.0002))

    async def live(site, cam, width):
        return _snap(), time.time(), ""
    monkeypatch.setattr(c, "live", live)
    page.goto(url + "/#cameras")
    page.wait_for_selector(".cam")
    tile = page.locator(".cam", has_text="Parking area")
    tile.get_by_role("button", name="Suggest name").click()
    page.wait_for_function("[...document.querySelectorAll('.rename-form input')].some(i => i.value === 'Car park entrance')")
    assert c.names["home.tapo-parking"] == "Parking area"                # a suggestion, not saved yet
    assert "cars come and go" in tile.locator(".rename-form textarea").input_value()
    tile.locator(".rename-form button[type=submit]").click()
    page.wait_for_function("document.querySelector('#cam-grid').innerText.includes('cars come and go')")
    assert c.names["home.tapo-parking"] == "Car park entrance"
    assert c.cam_info["home.tapo-parking"]["name_source"] == "model"     # saved as suggested
    page.click('nav button[data-tab="health"]')
    page.wait_for_function("document.querySelector('#h-seen').innerText.includes('cars come and go')")


def test_viewer_sees_descriptions_but_no_suggest_buttons(demo_server, page):
    c, url = demo_server
    c.cam_info["home.hik-2386"] = {"name": "Lobby", "description": "Indoor lobby by the front desk.", "name_source": "model"}
    c.names["home.hik-2386"] = "Lobby"
    page.goto(url + "/#cameras")
    page.wait_for_function("document.querySelector('#cam-grid').innerText.includes('front desk')")
    assert not page.get_by_role("button", name="Suggest name").first.is_visible()
    assert not page.locator("#cam-describe-all").is_visible()


@pytest.fixture(scope="module")
def multibox_server():
    """Two boxes judged in one multi-box call: a person (alerted) and a ladder (rejected)."""
    c = make_console()
    now = time.time()
    for eid, label, real, cost in (("m1", "person", True, 0.0004), ("m2", "person", False, 0)):
        c.index.add("events.verified.home.tapo-parking", {
            "event_id": eid, "site": "home", "camera": "tapo-parking", "real": real, "status": "verified",
            "ts": dt.datetime.fromtimestamp(now - 5, dt.timezone.utc).isoformat(),
            "claim": {"label": label, "confidence": 0.7, "bbox": [0.1, 0.1, 0.4, 0.6]},
            "verdict": {"real": real, "label": label if real else "none", "confidence": 0.9,
                        "description": "man in a blue jacket" if real else "a ladder against the wall"},
            "model": "test/model", "cost": cost, "mode": "cloud", "dedupe_of": None, "call_id": "c1",
            "checked_together": ["m2" if eid == "m1" else "m1"],
            "call": {"boxes": 2, "tokens_in": 1900, "tokens_out": 140, "cost": 0.0004}})
    c.index.add("alerts.home.tapo-parking", {"event_id": "m1", "event_ids": ["m1"], "rule": "people", "sinks": []})
    loop, url = serve(c)
    yield c, url
    loop.call_soon_threadsafe(loop.stop)


def test_event_checked_together_links_to_its_partner_boxes(multibox_server, page):
    _, url = multibox_server
    page.goto(url + "/#events")
    page.wait_for_selector('.ev[data-id="m1"]')
    page.locator('.ev[data-id="m1"]').click()
    page.wait_for_selector("#dlg[open]")
    kv = page.locator("#d-kv").inner_text()
    assert "Checked together" in kv and "with 1 other box" in kv and "Same object as" not in kv
    assert "$0.00040" in kv
    page.click('[data-together="m2"]')
    page.wait_for_function("document.querySelector('#d-desc').textContent.includes('ladder')")
    kv = page.locator("#d-kv").inner_text()
    assert "not real" in kv and "on the first box" in kv and "Same object as" not in kv


def test_events_api_returns_named_events(multibox_server):
    import urllib.request
    _, url = multibox_server
    d = json.loads(urllib.request.urlopen(url + "/api/events?ids=m2,nope,m1").read())
    assert [e["event_id"] for e in d["events"]] == ["m2", "m1"]
    assert d["events"][1]["state"] == "alert" and d["events"][0]["state"] == "rejected"


# ---- investigations

def test_owner_adds_an_event_to_a_new_investigation_and_deletes_it(server, page):
    c, url = server
    if not CLIP["mp4"]:
        pytest.skip("needs ffmpeg for a real clip")
    page.goto(url + "/#events")
    page.wait_for_selector('.ev[data-id="e2"]')
    page.click('.ev[data-id="e2"]')
    page.wait_for_selector("#dlg[open]")
    page.wait_for_function("document.querySelector('#d-inv-pick').options.length > 0")
    assert page.locator("#d-inv-pick").input_value() == ""                 # no open ones yet: "New investigation"
    assert page.locator("#d-inv-title").is_visible()
    page.fill("#d-inv-title", "Person at the shed")
    page.fill("#d-inv-note", "came over the back fence")
    page.click("#d-inv-add")
    page.wait_for_function("document.querySelector('#d-inv-msg').textContent.includes('Added, with its clip')")
    page.click("#d-inv-open")
    page.wait_for_selector("section#investigations:not([hidden]) #inv-detail:not([hidden])")
    page.wait_for_selector('#inv-items [data-item="e2"] video')
    assert "Person at the shed" in page.locator("#inv-head").inner_text()
    assert "came over the back fence" == page.locator('#inv-items [data-note]').input_value()
    assert "sha256" in page.locator("#inv-items .hash").inner_text()
    page.wait_for_function("document.querySelector('#inv-items video').readyState >= 1")   # the kept copy plays
    assert page.locator("#inv-export").get_attribute("href").endswith("/export")
    if os.environ.get("CVKIT_UI_SHOTS"):                                     # pictures for a PR, when asked for
        page.screenshot(path=os.environ["CVKIT_UI_SHOTS"] + "/console-investigation.png", full_page=True)
    page.click("#inv-back")
    page.wait_for_selector(".inv-card")
    assert "1 event" in page.locator(".inv-card").inner_text()
    if os.environ.get("CVKIT_UI_SHOTS"):
        page.screenshot(path=os.environ["CVKIT_UI_SHOTS"] + "/console-investigations.png")
    page.click(".inv-card")
    page.wait_for_selector("#inv-del")
    page.click("#inv-del")
    page.click("#inv-del-yes")
    page.wait_for_selector("#inv-home:not([hidden]) .empty")
    assert c.inv.store.blobs == {}


def test_viewer_sees_investigations_but_no_way_to_change_them(demo_server, page):
    c, url = demo_server
    page.goto(url + "/#investigations")
    page.wait_for_selector("section#investigations:not([hidden])")
    page.wait_for_selector("#inv-list .empty")
    assert not page.locator("#inv-new").is_visible()
    page.click('nav button[data-tab="events"]')
    page.locator(".ev").first.click()
    page.wait_for_selector("#dlg[open]")
    assert not page.locator("#d-inv").is_visible()


# ---- date filter and removing cameras

@pytest.fixture(scope="module")
def dated_server():
    """70 events three days ago (more than a page) on top of the usual four from the last few minutes."""
    from zoneinfo import ZoneInfo
    c = make_console()
    hob = ZoneInfo(c.cfg.tz)
    today = dt.datetime.now(hob).date()
    old_day = today - dt.timedelta(days=3)
    noon = dt.datetime(old_day.year, old_day.month, old_day.day, 12, tzinfo=hob)
    for i in range(70):                                   # more than a page (60) three days ago
        c.index.order.insert(i, f"old{i}")              # before the recent ones, oldest first
        c.index.events[f"old{i}"] = {"event_id": f"old{i}", "site": "home", "camera": "hik-2386", "status": "hailo",
                                     "ts": (noon + dt.timedelta(minutes=i)).astimezone(dt.timezone.utc).isoformat(),
                                     "claim": {"label": "person", "confidence": 0.5}}
        c.index.t[f"old{i}"] = (noon + dt.timedelta(minutes=i)).timestamp()
    loop, url = serve(c)
    yield c, url
    loop.call_soon_threadsafe(loop.stop)


def test_date_filter_uses_the_console_time_zone_and_load_more_keeps_it(dated_server, page):
    """The browser is in Los Angeles, the console in Hobart: "Today" means Hobart's today."""
    from zoneinfo import ZoneInfo
    c, url = dated_server
    hob = ZoneInfo(c.cfg.tz)
    today = dt.datetime.now(hob).date()
    old_day = today - dt.timedelta(days=3)
    recent = sum(1 for e in c.index.events.values()
                 if dt.datetime.fromisoformat(e["ts"]).astimezone(hob).date() == today)
    ctx = page.context.browser.new_context(timezone_id="America/Los_Angeles", viewport={"width": 1280, "height": 900})
    pg = ctx.new_page()
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    is_events = lambda r: "/api/events?" in r.url   # noqa: E731
    pg.goto(url + "/#events")
    pg.wait_for_selector(".ev")
    with pg.expect_request(is_events) as rq:
        pg.select_option("#f-when", "today")
    assert f"date_from={today.isoformat()}" in rq.value.url and f"date_to={today.isoformat()}" in rq.value.url
    pg.wait_for_function(f"document.querySelectorAll('.ev').length === {recent} || "
                         f"({recent} === 0 && !!document.querySelector('.empty'))")
    pg.select_option("#f-when", "custom")
    assert pg.locator("#f-from").is_visible() and pg.locator("#f-to").is_visible()
    pg.fill("#f-from", old_day.isoformat())
    pg.fill("#f-to", old_day.isoformat())
    pg.wait_for_function("document.querySelectorAll('.ev').length === 60")
    pg.wait_for_timeout(300)                                              # every change's reload has landed
    assert pg.locator(".ev").count() == 60                                # once each: no duplicates
    assert pg.locator(".ev").first.get_attribute("data-id") == "old69"
    with pg.expect_request(is_events) as rq:
        pg.click("#ev-more")                                              # Load more keeps the range
    assert f"date_from={old_day.isoformat()}" in rq.value.url and "before=" in rq.value.url
    pg.wait_for_function("document.querySelectorAll('.ev').length === 70")
    assert pg.locator("#ev-more").is_hidden()
    pg.select_option("#f-when", "7d")
    pg.wait_for_function("document.querySelectorAll('.ev').length === 60 && document.querySelector('.ev').dataset.id !== 'old69'")
    with pg.expect_request(is_events) as rq:
        pg.select_option("#f-when", "")
    assert "date_from" not in rq.value.url and pg.locator("#f-range").is_hidden()
    ctx.close()
    assert not errors, errors


@pytest.fixture(scope="module")
def fresh_server():
    c = make_console()
    loop, url = serve(c)
    yield c, url
    loop.call_soon_threadsafe(loop.stop)


def test_owner_removes_a_camera_with_an_in_page_confirm_and_restores_it(fresh_server, page):
    c, url = fresh_server
    page.on("dialog", lambda d: (_ for _ in ()).throw(AssertionError("window.confirm used")))
    page.goto(url + "/#cameras")
    page.wait_for_selector(".cam")
    assert not page.locator("#cam-removed-wrap").is_visible()             # nothing removed yet
    tile = page.locator(".cam", has_text="hik-2386")
    assert not tile.locator(".rm-confirm").is_visible()
    tile.locator("button.remove").click()
    assert tile.locator(".rm-confirm").is_visible()
    tile.locator("[data-rm-no]").click()                                   # Cancel: nothing happens
    assert not tile.locator(".rm-confirm").is_visible() and not c.removed
    tile.locator("button.remove").click()
    tile.locator("[data-rm-yes]").click()
    page.wait_for_function("document.querySelector('#cam-msg').textContent.includes('Removed')")
    msg = page.locator("#cam-msg").inner_text()
    assert "Still being detected by edge raspi" in msg and "detect.toml" in msg
    assert "home.hik-2386" in c.removed and "home.hik-2386" in c.removed_kv.data
    page.wait_for_selector("#cam-removed-wrap:not([hidden])")
    assert "hik-2386" not in page.locator("#cam-grid").inner_text()
    assert "hik-2386" in page.locator("#cam-removed").inner_text()
    assert "hik-2386" not in page.locator("#f-camera").inner_text()      # gone from the events picker
    page.get_by_role("button", name="Restore hik-2386").click()
    page.wait_for_function("document.querySelector('#cam-msg').textContent.includes('Restored')")
    page.wait_for_function("document.querySelector('#cam-grid').innerText.includes('hik-2386')")
    assert not c.removed and "home.hik-2386" not in c.removed_kv.data
    assert page.locator("#cam-removed-wrap").is_hidden()
    page.click('nav button[data-tab="events"]')
    page.wait_for_selector(".ev")
    assert page.locator(".ev").count() == 4
