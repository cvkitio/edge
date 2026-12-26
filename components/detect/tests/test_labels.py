"""Labels per site and camera from KV cvkit_labels: the merge, the tracker picking up a change, and (with a real
nats-server: $CVKIT_NATS_SERVER or nats-server on PATH) the watcher, including a write from a hub through the
edge's JetStream domain over a leaf link, and the edge keeping its lists while the link is down."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import time
from types import SimpleNamespace

import pytest

from cvkit_detect.events import Detection, EventPolicy, EventTracker
from cvkit_detect.labels import BUCKET, LabelWatcher, effective, key, parse

DEFAULT = frozenset({"person", "car", "truck"})


def entry(labels, mc=None):
    return parse(json.dumps({"labels": labels, **({"min_confidence": mc} if mc is not None else {})}))


def test_parse():
    assert parse(b'{"labels": ["person"], "min_confidence": 0.6}') == {"labels": frozenset({"person"}), "min_confidence": 0.6}
    assert parse(b'{"labels": ["person"]}')["min_confidence"] is None
    for bad in (b"", None, b"nope", b'{"labels": []}', b'{"labels": "person"}', b'{"labels": ["x"], "min_confidence": 2}'):
        assert parse(bad) is None


def test_camera_beats_site_beats_config():
    e = {key("plant"): entry(["person", "car", "truck", "bus"], 0.55), key("plant", "pump-1"): entry(["person"])}
    assert effective(DEFAULT, 0.5, e, "plant", "pump-1") == (frozenset({"person"}), 0.55, "camera")
    assert effective(DEFAULT, 0.5, e, "plant", "yard") == (frozenset({"person", "car", "truck", "bus"}), 0.55, "site")
    assert effective(DEFAULT, 0.5, e, "other", "x") == (DEFAULT, 0.5, "config")
    e[key("plant", "pump-1")] = entry(["person"], 0.7)
    assert effective(DEFAULT, 0.5, e, "plant", "pump-1")[1] == 0.7


def cam(site, name):
    return SimpleNamespace(cam=SimpleNamespace(site=site, name=name),
                           tracker=EventTracker(EventPolicy(labels=DEFAULT, min_frames=2, min_move=0, repeat_iou=0)))


def run_track(tracker, label, conf=0.9):
    out = []
    for i in range(4):
        out += tracker.update(i * 0.1, [Detection(7, label, conf, (0.1 + i * 0.05, 0.1, 0.3 + i * 0.05, 0.4))])
    return [e for e in out if e.kind == "start"]


def test_watcher_changes_what_the_tracker_reports():
    pump, yard = cam("plant", "pump-1"), cam("plant", "yard")
    w = LabelWatcher(DEFAULT, 0.5, [pump, yard])
    w.set(key("plant", "pump-1"), b'{"labels": ["person"]}')
    assert (pump.labels_from, yard.labels_from) == ("camera", "config")
    assert run_track(pump.tracker, "car") == []                       # pump room: cars no longer count
    assert len(run_track(yard.tracker, "car")) == 1                   # the yard still reports them
    w.set(key("plant"), b'{"labels": ["person", "dog"], "min_confidence": 0.8}')
    assert yard.tracker.policy.labels == frozenset({"person", "dog"}) and yard.labels_from == "site"
    assert run_track(cam_with(yard), "dog", conf=0.7) == []           # under the site's 0.8
    w.set(key("plant", "pump-1"), None)                               # override deleted: back to the site's
    assert pump.labels_from == "site" and pump.tracker.policy.min_confidence == 0.8
    w.set(key("plant"), b"garbage")                                    # a bad entry is ignored, not applied
    assert yard.tracker.policy.labels == DEFAULT and yard.labels_from == "config"
    assert yard.tracker.policy.min_frames == 2                        # the rest of the policy is untouched


def cam_with(c):
    return EventTracker(c.tracker.policy)


# -- real NATS ---------------------------------------------------------------------------------------------
def nats_bin():
    p = os.environ.get("CVKIT_NATS_SERVER") or shutil.which("nats-server")
    return p if p and os.path.isfile(p) else None


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def start(conf_text, tmp, name):
    conf = tmp / f"{name}.conf"
    conf.write_text(conf_text)
    return subprocess.Popen([nats_bin(), "-c", str(conf)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def wait_port(port, t=5):
    end = time.time() + t
    while time.time() < end:
        try:
            socket.create_connection(("127.0.0.1", port), 0.1).close()
            return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(port)


async def until(pred, t=8):
    end = time.time() + t
    while time.time() < end:
        if pred():
            return True
        await asyncio.sleep(0.1)
    return False


@pytest.fixture()
def topology(tmp_path):
    """A hub (domain hub, leaf listener) and an edge (domain site-b) linked to it, like adding-a-site.md."""
    if not nats_bin():
        pytest.skip("no nats-server (set CVKIT_NATS_SERVER)")
    hub_p, leaf_p, edge_p = free_port(), free_port(), free_port()
    hub = start(f'listen: 127.0.0.1:{hub_p}\nserver_name: hub\njetstream {{ domain: hub, store_dir: "{tmp_path}/hub" }}\n'
                f'leafnodes {{ listen: 127.0.0.1:{leaf_p}, authorization {{ user: leaf, password: pw }} }}\n', tmp_path, "hub")
    edge_conf = (f'listen: 127.0.0.1:{edge_p}\nserver_name: cvkit-site-b\njetstream {{ domain: site-b, store_dir: "{tmp_path}/edge" }}\n'
                 f'leafnodes {{ remotes [{{ urls: ["nats-leaf://leaf:pw@127.0.0.1:{leaf_p}"], '
                 f'deny_imports: ["events.>", "snapshots.>"], deny_exports: ["events.>", "snapshots.>"] }}] }}\n')
    edge = start(edge_conf, tmp_path, "edge")
    wait_port(hub_p)
    wait_port(edge_p)
    st = {"hub": hub, "edge": edge}
    yield SimpleNamespace(hub=f"nats://127.0.0.1:{hub_p}", edge=f"nats://127.0.0.1:{edge_p}", procs=st)
    for p in st.values():
        p.terminate()
        p.wait(5)


def test_hub_writes_through_the_edge_domain_and_the_edge_applies_it_live(topology):
    import nats

    async def go():
        edge_nc = await nats.connect(topology.edge)
        pump, yard = cam("site-b", "pump-1"), cam("site-b", "yard")
        w = LabelWatcher(DEFAULT, 0.5, [pump, yard])
        task = asyncio.create_task(w.run(edge_nc.jetstream()))       # the detector: its own server, own domain
        hub_nc = await nats.connect(topology.hub)
        js = hub_nc.jetstream(domain="site-b")                       # the console: through $JS.site-b.API
        kv = None
        for _ in range(50):                                          # the leaf link takes a moment to come up
            try:
                kv = await js.key_value(BUCKET)
                break
            except Exception:  # noqa: BLE001
                await asyncio.sleep(0.2)
        assert kv is not None, "the hub couldn't reach the edge's bucket over the leaf link"
        await kv.put(key("site-b", "pump-1"), b'{"labels": ["person"]}')
        assert await until(lambda: pump.tracker.policy.labels == frozenset({"person"}))
        assert yard.tracker.policy.labels == DEFAULT
        await kv.put(key("site-b"), b'{"labels": ["person", "car", "truck", "bus"], "min_confidence": 0.6}')
        assert await until(lambda: yard.labels_from == "site" and yard.tracker.policy.min_confidence == 0.6)
        # the bucket is on the edge: it's there with the hub gone, and a restarted detector reads it locally
        topology.procs["hub"].terminate()
        topology.procs["hub"].wait(5)
        w2 = LabelWatcher(DEFAULT, 0.5, [cam("site-b", "pump-1")])
        t2 = asyncio.create_task(w2.run(edge_nc.jetstream()))
        assert await until(lambda: w2.cams[0].tracker.policy.labels == frozenset({"person"}))
        # an override deleted (locally here) is picked up as a delete
        await (await edge_nc.jetstream().key_value(BUCKET)).delete(key("site-b", "pump-1"))
        assert await until(lambda: pump.labels_from == "site")
        for t in (task, t2):
            t.cancel()
        await edge_nc.close()
        await hub_nc.close()
    asyncio.run(go())
