"""Zoom on a read-only (viewer) console: off unless [console] viewer_zoom, GET only (the edge box decodes the clip
frame, nothing is uploaded), and at most superres_at_once super-resolutions at a time (429 past that)."""
import io
import json
import threading
import time
import urllib.error
import urllib.request

import pytest
from PIL import Image

from test_console_ui import FakeMsg, make_console, serve

BOX = "box=0.30,0.20,0.60,0.70"


def frame_jpeg(w=320, h=180):
    im = Image.new("RGB", (w, h), (40, 40, 40))
    for x in range(0, w, 16):
        for y in range(0, h, 16):
            im.putpixel((x, y), (250, 250, 250))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=92)
    return buf.getvalue()


def zoom_console(**cfg):
    c = make_console(role="viewer", **cfg)
    asked = []
    real = c.nc.request

    async def request(subject, payload, timeout=5):
        if subject.startswith("edge.frame."):
            asked.append((subject, json.loads(payload)))
            return FakeMsg(frame_jpeg(), {"Content-Type": "image/jpeg"})
        return await real(subject, payload, timeout=timeout)
    c.nc.request = request
    c.asked = asked
    return c


def get(url, path):
    try:
        r = urllib.request.urlopen(url + path, timeout=30)
        return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


@pytest.fixture(scope="module")
def off():
    c = zoom_console()
    loop, url = serve(c)
    yield c, url
    loop.call_soon_threadsafe(loop.stop)


@pytest.fixture(scope="module")
def on():
    c = zoom_console(viewer_zoom=True)
    loop, url = serve(c)
    yield c, url
    loop.call_soon_threadsafe(loop.stop)


def test_viewer_has_no_zoom_by_default(off):
    c, url = off
    assert json.loads(get(url, "/api/me")[1])["zoom"] is False
    assert get(url, "/api/snapshot/e2/zoom")[0] == 403
    assert get(url, f"/api/events/e2/clip/zoom?t=1&{BOX}")[0] == 403
    assert not c.asked


def test_viewer_zooms_a_clip_region_with_viewer_zoom(on):
    c, url = on
    assert json.loads(get(url, "/api/me")[1])["zoom"] is True
    assert get(url, "/api/snapshot/e2/zoom")[0] != 403                 # allowed through (no snapshot in the fakes)
    st, body, hdr = get(url, f"/api/events/e2/clip/zoom?t=1.234&{BOX}")
    assert st == 200, body
    im = Image.open(io.BytesIO(body))
    assert abs(im.size[0] - 96 * 4) <= 8 and abs(im.size[1] - 90 * 4) <= 8      # the box (96x90 px), 4x
    subj, req = c.asked[-1]
    assert subj == "edge.frame.home.hik-2386" and req["t"] == 1.23 and req["file"].endswith(".mp4")
    n = len(c.asked)
    assert get(url, f"/api/events/e2/clip/zoom?t=1.234&{BOX}")[0] == 200 and len(c.asked) == n   # cached
    # still read-only: no uploads, no writes
    r = urllib.request.Request(url + "/api/superres", data=frame_jpeg(), method="POST",
                               headers={"Content-Type": "image/jpeg"})
    with pytest.raises(urllib.error.HTTPError) as ex:
        urllib.request.urlopen(r, timeout=10)
    assert ex.value.code == 403


@pytest.mark.parametrize("q", ["t=1", "t=x&" + BOX, "t=-1&" + BOX, "t=1&box=0.5,0.5,0.4,0.6", "t=1&box=0,0,1.2,1",
                               "t=1&box=0,0,1"])
def test_clip_zoom_rejects_bad_parameters(on, q):
    assert get(on[1], f"/api/events/e2/clip/zoom?{q}")[0] == 400


def test_tiny_box_is_grown_to_the_minimum(on):
    st, body, hdr = get(on[1], "/api/events/e2/clip/zoom?t=2&box=0.5,0.5,0.501,0.501")
    x0, y0, x1, y1 = map(float, hdr["X-Zoom-Box"].split(","))
    assert st == 200 and x1 - x0 >= 0.059 and y1 - y0 >= 0.059 and abs((x0 + x1) / 2 - 0.5) < 0.002


def test_one_superres_at_a_time_then_429(monkeypatch):
    from cvkit_verify import superres
    real = superres.zoom

    def slow(*a, **k):
        time.sleep(1.5)
        return real(*a, **k)
    monkeypatch.setattr(superres, "zoom", slow)
    c = zoom_console(viewer_zoom=True, superres_at_once=1)
    loop, url = serve(c)
    try:
        res = []
        ts = [threading.Thread(target=lambda i=i: res.append(get(url, f"/api/events/e2/clip/zoom?t={i}&{BOX}")[0]))
              for i in range(3)]
        for t in ts:
            t.start()
            time.sleep(0.3)
        for t in ts:
            t.join()
        assert sorted(res) == [200, 429, 429]
        assert c.sr_busy == 0
        assert get(url, f"/api/events/e2/clip/zoom?t=5&{BOX}")[0] == 200      # free again
    finally:
        loop.call_soon_threadsafe(loop.stop)
