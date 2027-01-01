"""Investigations: attaching copies the clip and snapshot so they outlive the edge box's copy; roles; export.

API tests run against the real console app with an in-memory store and a fake edge box. The store test at the end
runs against a real nats-server when there is one (CVKIT_NATS_SERVER or nats-server on the PATH).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import time
import zipfile

import pytest

from cvkit_verify import auth
from cvkit_verify import investigations as invlib

CLIP = bytes(range(256)) * 1200          # 300 KB: more than one 128 KB chunk, and more than one edge chunk
SNAP = b"\xff\xd8\xff\xe0" + b"jpeg" * 500


class FakeMsg:
    def __init__(self, data, headers=None):
        self.data, self.headers = data, headers or {}


class FakeEdge:
    """The edge box's clip responders: e1 and e3 have clips until ``gone`` says otherwise; e2 never had one."""

    def __init__(self):
        self.gone: set[str] = set()
        self.offline = False
        self.is_connected = True

    async def request(self, subject, payload, timeout=5):
        if self.offline:
            raise asyncio.TimeoutError()
        if subject.startswith("edge.clips."):
            return FakeMsg(json.dumps([{"file": f"cam/{e}.mp4", "events": [e], "start": 1000.0, "end": 1030.0,
                                        "source": "sub"} for e in ("e1", "e3", "o1") if e not in self.gone]).encode())
        if subject.startswith("edge.clip."):
            off = json.loads(payload)["offset"]
            return FakeMsg(CLIP[off:off + 64_000], {"Cvkit-Total": str(len(CLIP))})
        raise asyncio.TimeoutError()


def make(role="owner", store=None, **cfg):
    from cvkit_verify.console import Console, ConsoleConfig
    c = Console(ConsoleConfig(role=role, nats_monitor="", **cfg))
    c.nc = FakeEdge()
    c.js = None
    c.inv = invlib.Investigations(store or invlib.MemoryInvestigationStore())
    now = time.time()
    for i, (eid, site, cam) in enumerate([("e1", "home", "gate"), ("e2", "home", "yard"), ("e3", "home", "gate"),
                                          ("o1", "other", "dock")]):
        ts = dt.datetime.fromtimestamp(now - 60 * (i + 1), dt.timezone.utc).isoformat()
        c.index.add(f"events.verified.{site}.{cam}", {
            "event_id": eid, "site": site, "camera": cam, "ts": ts, "real": True, "status": "verified",
            "claim": {"label": "person", "confidence": 0.8, "bbox": [0.1, 0.1, 0.4, 0.6]},
            "verdict": {"real": True, "label": "person", "confidence": 0.9, "description": f"someone at the {cam}"}})

    async def snapshot(eid):
        return SNAP if eid in c.index.events else None
    c.snapshot = snapshot
    return c


def run(c, fn):
    from aiohttp.test_utils import TestClient, TestServer

    async def go():
        async with TestClient(TestServer(c.app())) as cl:
            return await fn(cl)
    return asyncio.run(go())


async def new_inv(cl, **kw):
    r = await cl.post("/api/investigations", json={"title": "Break-in at the gate", "notes": "fence cut", **kw})
    assert r.status == 201, await r.text()
    return await r.json()


def test_create_attach_copies_clip_and_snapshot_and_outlives_the_edge():
    c = make()

    async def fn(cl):
        inv = await new_inv(cl)
        assert inv["status"] == "open" and inv["created_by"] == "owner" and inv["items"] == []
        r = await cl.post(f"/api/investigations/{inv['id']}/items", json={"event_id": "e1", "note": "first sighting"})
        assert r.status == 201, await r.text()
        it = await r.json()
        assert not it["clip_missing"] and it["clip"]["size"] == len(CLIP)
        assert it["clip"]["sha256"] == hashlib.sha256(CLIP).hexdigest()
        assert it["snapshot"]["sha256"] == hashlib.sha256(SNAP).hexdigest()
        assert it["event"]["verdict"]["description"] == "someone at the gate" and it["note"] == "first sighting"
        assert it["added_by"] == "owner" and it["site"] == "home"
        # attaching again is harmless
        r = await cl.post(f"/api/investigations/{inv['id']}/items", json={"event_id": "e1"})
        assert r.status == 200 and (await r.json())["already"]

        # the edge box deletes its clip, the console forgets it, the event ages out: the copy still plays
        c.nc.gone.add("e1")
        c.nc.offline = True
        c.clip_metas.clear()                 # the clip cache is files now (clipstore.py); the edge is offline
        c.index.events.pop("e1")
        r = await cl.get(f"/api/investigations/{inv['id']}/items/e1/clip")
        assert r.status == 200 and await r.read() == CLIP and r.headers["Accept-Ranges"] == "bytes"
        r = await cl.get(f"/api/investigations/{inv['id']}/items/e1/clip", headers={"Range": "bytes=100-200099"})
        assert r.status == 206 and await r.read() == CLIP[100:200100]
        assert r.headers["Content-Range"] == f"bytes 100-200099/{len(CLIP)}"
        r = await cl.get(f"/api/investigations/{inv['id']}/items/e1/clip", headers={"Range": "bytes=-10"})
        assert r.status == 206 and await r.read() == CLIP[-10:]
        r = await cl.get(f"/api/investigations/{inv['id']}/items/e1/clip", headers={"Range": f"bytes={len(CLIP)}-"})
        assert r.status == 416
        r = await cl.get(f"/api/investigations/{inv['id']}/items/e1/snapshot")
        assert r.status == 200 and await r.read() == SNAP

        full = await (await cl.get(f"/api/investigations/{inv['id']}")).json()
        assert full["item_count"] == 1 and full["sites"] == ["home"] and full["bytes"] == len(CLIP) + len(SNAP)
        lst = await (await cl.get("/api/investigations?event=e1")).json()
        assert [x["id"] for x in lst["investigations"]] == [inv["id"]] and lst["investigations"][0]["has_event"]

        # annotate, close (everything stays), can't add while closed, reopen
        r = await cl.patch(f"/api/investigations/{inv['id']}/items/e1", json={"note": "the same person as on Tuesday"})
        assert (await r.json())["note"] == "the same person as on Tuesday"
        r = await cl.patch(f"/api/investigations/{inv['id']}", json={"status": "closed", "notes": "handed to police"})
        body = await r.json()
        assert body["status"] == "closed" and body["closed_at"] and body["item_count"] == 1
        assert (await cl.post(f"/api/investigations/{inv['id']}/items", json={"event_id": "e3"})).status == 409
        assert (await cl.patch(f"/api/investigations/{inv['id']}", json={"status": "lost"})).status == 400
        assert (await (await cl.get(f"/api/investigations/{inv['id']}/items/e1/clip")).read()) == CLIP
        r = await cl.patch(f"/api/investigations/{inv['id']}", json={"status": "open"})
        assert (await r.json())["closed_at"] is None
    run(c, fn)
    assert len(c.inv.store.blobs) == 2      # nothing expired


def test_clip_missing_still_keeps_the_event_and_snapshot():
    c = make()

    async def fn(cl):
        inv = await new_inv(cl)
        r = await cl.post(f"/api/investigations/{inv['id']}/items", json={"event_id": "e2"})   # no clip on the box
        assert r.status == 201, await r.text()
        it = await r.json()
        assert it["clip_missing"] and it["clip"] is None and "no clip" in it["clip_note"]
        assert it["snapshot"]["size"] == len(SNAP) and it["event"]["event_id"] == "e2"
        r = await cl.get(f"/api/investigations/{inv['id']}/items/e2/clip")
        assert r.status == 404 and "no clip was kept" in await r.text()
        c.nc.offline = True                                       # box offline: kept too, with that reason
        r = await cl.post(f"/api/investigations/{inv['id']}/items", json={"event_id": "e3"})
        it = await r.json()
        assert r.status == 201 and it["clip_missing"] and "didn't answer" in it["clip_note"]
        assert (await cl.post(f"/api/investigations/{inv['id']}/items", json={"event_id": "nope"})).status == 404
        full = await (await cl.get(f"/api/investigations/{inv['id']}")).json()
        assert full["clips_missing"] == 2
    run(c, fn)


def test_export_zip_has_clips_snapshots_and_manifest_with_hashes():
    c = make()

    async def fn(cl):
        inv = await new_inv(cl)
        for eid in ("e1", "e2"):
            assert (await cl.post(f"/api/investigations/{inv['id']}/items", json={"event_id": eid, "note": "n-" + eid})).status == 201
        r = await cl.get(f"/api/investigations/{inv['id']}/export")
        assert r.status == 200 and r.headers["Content-Type"] == "application/zip"
        assert "attachment" in r.headers["Content-Disposition"]
        return await r.read()
    data = run(c, fn)
    z = zipfile.ZipFile(io.BytesIO(data))
    assert z.testzip() is None
    names = z.namelist()
    clips = [n for n in names if n.startswith("clips/")]
    snaps = [n for n in names if n.startswith("snapshots/")]
    assert len(clips) == 1 and clips[0].endswith("_gate_e1.mp4") and z.read(clips[0]) == CLIP
    assert len(snaps) == 2 and all(z.read(n) == SNAP for n in snaps)
    m = json.loads(z.read("manifest.json"))
    assert m["schema"] == "cvkit.investigation.v1" and m["investigation"]["title"] == "Break-in at the gate"
    rows = {r["event_id"]: r for r in m["items"]}
    assert rows["e1"]["clip"]["sha256"] == hashlib.sha256(CLIP).hexdigest() and rows["e1"]["clip"]["verified"]
    assert rows["e2"]["clip_missing"] and "clip" not in rows["e2"] and rows["e2"]["note"] == "n-e2"
    assert rows["e1"]["event"]["verdict"]["description"] == "someone at the gate"
    sums = z.read("SHA256SUMS").decode()
    assert f"{hashlib.sha256(CLIP).hexdigest()}  {clips[0]}" in sums and sums.count("\n") == 3
    page = z.read("manifest.html").decode()
    assert "Break-in at the gate" in page and clips[0] in page and hashlib.sha256(CLIP).hexdigest() in page


def test_only_the_owner_removes_or_deletes():
    store = invlib.MemoryInvestigationStore()
    owner = make(store=store)
    holder = {}

    async def setup(cl):
        inv = await new_inv(cl)
        await cl.post(f"/api/investigations/{inv['id']}/items", json={"event_id": "e1"})
        holder["id"] = inv["id"]
    run(owner, setup)
    iid = holder["id"]

    rev = make("reviewer", store=store)

    async def as_reviewer(cl):
        await rev.inv.load()
        inv = await new_inv(cl, title="Reviewer's own")                         # reviewers open investigations,
        assert inv["created_by"] == "reviewer"
        r = await cl.post(f"/api/investigations/{iid}/items", json={"event_id": "e3", "note": "x"})
        assert r.status == 201, await r.text()                                   # add events,
        assert (await cl.patch(f"/api/investigations/{iid}/items/e3", json={"note": "y"})).status == 200   # annotate,
        assert (await cl.patch(f"/api/investigations/{iid}", json={"status": "closed"})).status == 200     # and close
        assert (await cl.delete(f"/api/investigations/{iid}/items/e1")).status == 403                     # but not remove
        assert (await cl.delete(f"/api/investigations/{iid}")).status == 403                              # or delete
        assert (await cl.get(f"/api/investigations/{iid}/items/e1/clip")).status == 200
    run(rev, as_reviewer)
    assert len(store.blobs) == 4

    async def as_owner(cl):
        await owner.inv.load()
        assert (await cl.delete(f"/api/investigations/{iid}/items/e3")).status == 200
        assert (await cl.get(f"/api/investigations/{iid}/items/e3/clip")).status == 404
        r = await cl.delete(f"/api/investigations/{iid}")
        assert r.status == 200 and (await r.json())["items"] == 1
        assert (await cl.get(f"/api/investigations/{iid}")).status == 404
    owner.inv = invlib.Investigations(store)
    run(owner, as_owner)
    assert store.blobs == {} and not any(k.startswith(f"item.{iid}") for k in store.docs_)


def test_viewer_is_read_only():
    store = invlib.MemoryInvestigationStore()
    owner = make(store=store)
    holder = {}

    async def setup(cl):
        inv = await new_inv(cl)
        await cl.post(f"/api/investigations/{inv['id']}/items", json={"event_id": "e1"})
        holder["id"] = inv["id"]
    run(owner, setup)
    iid = holder["id"]
    viewer = make("viewer", store=store)

    async def fn(cl):
        await viewer.inv.load()
        for method, path, body in [("POST", "/api/investigations", {"title": "x"}),
                                   ("PATCH", f"/api/investigations/{iid}", {"notes": "x"}),
                                   ("DELETE", f"/api/investigations/{iid}", None),
                                   ("POST", f"/api/investigations/{iid}/items", {"event_id": "e3"}),
                                   ("PATCH", f"/api/investigations/{iid}/items/e1", {"note": "x"}),
                                   ("DELETE", f"/api/investigations/{iid}/items/e1", None)]:
            r = await cl.request(method, path, json=body)
            assert r.status == 403, (method, path, r.status)
        assert (await cl.get("/api/investigations")).status == 200
        assert (await cl.get(f"/api/investigations/{iid}/items/e1/clip")).status == 200
        assert (await cl.get(f"/api/investigations/{iid}/export")).status == 200
    run(viewer, fn)
    assert len(store.docs_) == 2 and len(store.blobs) == 2


def test_site_restricted_people_see_and_attach_only_their_sites():
    store = invlib.MemoryInvestigationStore()
    c = make(store=store)
    c.cfg.auth = auth.load({"mode": "basic", "users": {"boss": "owner", "guard": {"role": "reviewer", "sites": ["home"]},
                                                       "far": {"role": "reviewer", "sites": ["other"]}}})
    as_ = lambda u: {"X-WebAuth-User": u}   # noqa: E731

    async def fn(cl):
        r = await cl.post("/api/investigations", json={"title": "Dock theft"}, headers=as_("boss"))
        dock = (await r.json())["id"]
        assert (await r.json())["created_by"] == "boss"
        await cl.post(f"/api/investigations/{dock}/items", json={"event_id": "o1"}, headers=as_("boss"))
        r = await cl.post("/api/investigations", json={"title": "Gate"}, headers=as_("guard"))   # their one site
        gate = await r.json()
        assert r.status == 201 and gate["sites"] == ["home"] and gate["created_by"] == "guard"
        lst = await (await cl.get("/api/investigations", headers=as_("guard"))).json()
        assert [x["id"] for x in lst["investigations"]] == [gate["id"]]          # not the other site's
        assert (await cl.get(f"/api/investigations/{dock}", headers=as_("guard"))).status == 404
        assert (await cl.get(f"/api/investigations/{dock}/items/o1/clip", headers=as_("guard"))).status == 404
        r = await cl.post(f"/api/investigations/{gate['id']}/items", json={"event_id": "o1"}, headers=as_("guard"))
        assert r.status == 404                                                   # another site's event
        r = await cl.post(f"/api/investigations/{gate['id']}/items", json={"event_id": "e1"}, headers=as_("guard"))
        assert r.status == 201 and (await r.json())["added_by"] == "guard"
        r = await cl.post("/api/investigations", json={"title": "x", "site": "other"}, headers=as_("guard"))
        assert r.status == 404
        lst = await (await cl.get("/api/investigations", headers=as_("boss"))).json()
        assert len(lst["investigations"]) == 2                                   # every site
        lst = await (await cl.get("/api/investigations", headers=as_("far"))).json()
        assert [x["id"] for x in lst["investigations"]] == [dock]
    run(c, fn)


def test_storage_tab_lists_investigation_storage():
    c = make()
    c.http = None

    async def fn(cl):
        inv = await new_inv(cl)
        await cl.post(f"/api/investigations/{inv['id']}/items", json={"event_id": "e1"})

        async def no_streams(*a, **k):
            return []
        c.stream_items = no_streams
        d = await (await cl.get("/api/storage?refresh=1")).json()
        it = next(x for x in d["items"] if x["kind"] == "investigations")
        assert it["bytes"] == len(CLIP) + len(SNAP) and it["messages"] == 2 and "kept until deleted" in it["note"]
    run(c, fn)


def test_full_store_refuses_and_drops_nothing():
    c = make(store=invlib.MemoryInvestigationStore(limit=len(CLIP) + len(SNAP) + 10))

    async def fn(cl):
        inv = await new_inv(cl)
        assert (await cl.post(f"/api/investigations/{inv['id']}/items", json={"event_id": "e1"})).status == 201
        r = await cl.post(f"/api/investigations/{inv['id']}/items", json={"event_id": "e3"})
        assert r.status == 507 and "nothing was dropped" in await r.text()
        full = await (await cl.get(f"/api/investigations/{inv['id']}")).json()
        assert [i["event_id"] for i in full["items"]] == ["e1"]
    run(c, fn)
    assert len(c.inv.store.blobs) == 2


def test_unavailable_store_answers_503_and_the_rest_works():
    c = make()
    c.inv = None

    async def fn(cl):
        assert (await cl.get("/api/investigations")).status == 503
        assert (await cl.get("/api/events")).status == 200
    run(c, fn)


# -- against a real NATS server --------------------------------------------------------------------------------
@pytest.fixture()
def nats_url(tmp_path):
    exe = os.environ.get("CVKIT_NATS_SERVER") or shutil.which("nats-server")
    if not exe or not os.path.isfile(exe):
        pytest.skip("no nats-server (set CVKIT_NATS_SERVER)")
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    conf = tmp_path / "hub.conf"
    conf.write_text(f'listen: 127.0.0.1:{port}\njetstream {{ store_dir: "{tmp_path}/js" }}\n')
    proc = subprocess.Popen([exe, "-c", str(conf)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 0.1).close()
            break
        except OSError:
            time.sleep(0.05)
    yield f"nats://127.0.0.1:{port}"
    proc.terminate()
    proc.wait(5)


def test_nats_store_keeps_documents_and_streams_blobs(nats_url):
    import nats

    async def go():
        nc = await nats.connect(nats_url)
        js = nc.jetstream()
        store = await invlib.NatsInvestigationStore.open(js)
        si = await js.stream_info(f"OBJ_{invlib.OBJ_BUCKET}")
        assert not si.config.max_age and str(getattr(si.config.discard, "value", si.config.discard)) == "new" and str(getattr(si.config.storage, "value", si.config.storage)) == "file"
        kvi = await js.stream_info(f"KV_{invlib.KV_BUCKET}")
        assert not kvi.config.max_age
        inv = invlib.Investigations(store)
        await inv.load()
        assert inv.invs == {}
        big = os.urandom(700_000)            # six object-store chunks
        doc = await inv.create("Night of the 3rd", "", "owner", ["home"])

        async def snapshot():
            return SNAP

        async def clip():
            return big, {"start": 1.0, "source": "main"}
        event = {"event_id": "ev-1", "site": "home", "camera": "gate", "ts": "2026-12-03T01:02:03+00:00"}
        it = await inv.attach(doc["id"], event, None, by="owner", note="", camera_name="Gate", snapshot=snapshot, clip=clip)
        assert it["clip"]["sha256"] == hashlib.sha256(big).hexdigest() and it["clip"]["size"] == len(big)

        async def read(name, a=0, b=None):
            return b"".join([c async for c in store.read_blob(name, a, b)])
        assert await read(it["clip"]["object"]) == big
        assert await read(it["clip"]["object"], 131_000, 400_123) == big[131_000:400_123]
        assert await read(it["clip"]["object"], 699_990) == big[699_990:]
        assert await read(it["snapshot"]["object"]) == SNAP
        u = await store.usage()
        assert u["objects"] == 2 and u["bytes"] >= len(big) and u["limit"] == 0
        # a second console (or a restart) sees the same
        again = invlib.Investigations(await invlib.NatsInvestigationStore.open(js))
        await again.load()
        assert again.items[doc["id"]]["ev-1"]["clip"]["sha256"] == it["clip"]["sha256"]
        # export over the real store
        parts = []

        async def out(b):
            parts.append(b)
        await again.export(doc["id"], out, by="owner")
        z = zipfile.ZipFile(io.BytesIO(b"".join(parts)))
        assert z.read(json.loads(z.read("manifest.json"))["items"][0]["clip"]["file"]) == big
        await again.delete(doc["id"])
        assert await store.blob_size(it["clip"]["object"]) is None and (await store.usage())["objects"] == 0
        assert await store.docs() == {}
        await nc.close()
    asyncio.run(go())
