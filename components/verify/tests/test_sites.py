"""Multi-site: the site list (config + KV), the Admin tab's API and roles, the files it generates for a new site,
and the hub's DETECT stream sources.

The last two tests run against a real nats-server with JetStream when one is found ($CVKIT_NATS_SERVER, or
nats-server on PATH); otherwise they are skipped.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import time
import tomllib

import pytest

from cvkit_verify import sites as S


def req(**kw):
    body = {"name": "site-b", "hub": "hub.example:7422", "cidrs": "10.0.20.0/24", "labels": ["person", "car"]}
    body.update(kw)
    return S.SiteRequest.parse(body)


# -- form validation and generated files ---------------------------------------------------------------------
def test_site_request_defaults_and_validation():
    r = req()
    assert (r.domain, r.edge, r.mode, r.backend, r.cidrs) == ("site-b", "site-b-edge", "leaf", "onnx", ["10.0.20.0/24"])
    assert req(hub="hub.example").hub == "hub.example:7422"            # leaf port by default
    assert req(hub="nats-leaf://hub.example:7422").hub == "hub.example:7422"
    for bad in ({"name": "site b"}, {"name": "a.b"}, {"domain": "x.y"}, {"hub": "leaf:pw@hub.example:7422"},
                {"cidrs": "10.0.20.0/33"}, {"cidrs": "", "cameras": ""}, {"labels": ["person", "unicorn"]},
                {"backend": "tpu"}, {"mode": "cloud"}, {"image": "x; rm -rf /"},
                {"cidrs": "", "cameras": "gate rtsp://admin:hunter2@10.0.20.11/Streaming/Channels/102"},
                {"cidrs": "", "cameras": "gate http://10.0.20.11/"}, {"cidrs": "", "cameras": "just-a-name"}):
        with pytest.raises(ValueError):
            req(**bad)
    r = req(cidrs="", cameras="# comment\ngate rtsp://${CAMERA_USER}:${CAMERA_PASS}@10.0.20.11/Streaming/Channels/102\n"
                                "yard rtsp://viewer:${CAMERA_PASS}@10.0.20.12/axis-media/media.amp\n")
    assert [c["name"] for c in r.cameras] == ["gate", "yard"]


def test_inline_secret():
    assert S.inline_secret("rtsp://u:p@10.0.20.1/x")
    assert not S.inline_secret("rtsp://${CAMERA_USER}:${CAMERA_PASS}@10.0.20.1/x")
    assert not S.inline_secret("rtsp://viewer:${CAMERA_PASS}@10.0.20.1/x")
    assert not S.inline_secret("rtsp://10.0.20.1/x")


def test_generated_files_for_a_linked_docker_site():
    g = S.generate(req(domain="siteb"))
    files = {f["name"]: f["text"] for f in g["files"]}
    det = tomllib.loads(files["detect.toml"])
    assert (det["site"], det["edge"], det["nats"]["url"], det["nats"]["embedded"]) == \
        ("site-b", "site-b-edge", "nats://127.0.0.1:4222", False)
    assert det["model"]["backend"] == "onnx" and det["model"]["onnx_model"].endswith("yolox_tiny.onnx")
    assert det["discover"]["cidrs"] == ["10.0.20.0/24"] and det["events"]["labels"] == ["person", "car"]
    conf = files["nats.conf"]
    assert 'domain: "siteb"' in conf and "urls: [$LEAF_URL]" in conf and 'server_name: "cvkit-site-b"' in conf
    assert conf.count('["events.>", "snapshots.>"]') == 2                 # deny both ways
    assert '-e NATS_ARGS="-c /config/nats.conf"' in g["run"] and "--env-file /etc/cvkit/leaf.env" in g["run"]
    assert "--network host" in g["run"] and S.DEFAULT_IMAGE in g["run"]
    assert "op read" in g["secrets"] and "nats-leaf://leaf:%s@hub.example:7422" in g["secrets"]
    assert "chmod 600" in g["secrets"]
    assert "hub-streams.sh --local" in g["hub"] and "siteb" in g["hub"]
    assert "--js-domain siteb stream info EDGE_DETECT" in g["verify"]
    # nothing secret-looking ends up in any generated text
    assert "password" not in json.dumps(det).lower()


def test_generated_files_for_camera_list_hailo_and_beside():
    r = req(cidrs="", cameras="gate rtsp://${CAMERA_USER}:${CAMERA_PASS}@10.0.20.11/Streaming/Channels/102",
            backend="hailo")
    g = S.generate(r)
    det = tomllib.loads(g["files"][0]["text"])
    assert det["camera"] == [{"name": "gate", "url": "rtsp://${CAMERA_USER}:${CAMERA_PASS}@10.0.20.11/Streaming/Channels/102",
                              "fps": 10}]
    assert "discover" not in det and det["model"]["backend"] == "hailo" and "docker run" not in g["run"]
    g = S.generate(req(mode="beside", hub_nats="nats://hub-nats.example:4222"))
    assert [f["name"] for f in g["files"]] == ["detect.toml"]                # no NATS of its own
    det = tomllib.loads(g["files"][0]["text"])
    assert det["nats"]["url"] == "nats://hub-nats.example:4222"
    assert "LEAF" not in g["secrets"] and "Option a" in g["hub"]
    assert S.record(S.SiteRequest.parse({"name": "x", "mode": "beside", "cidrs": "10.0.0.0/24"}))["domain"] == ""


# -- stream sources --------------------------------------------------------------------------------------------
def test_merge_and_drop_sources_keep_the_rest():
    cfg = {"name": "DETECT", "sources": [{"name": "EDGE_DETECT"},
                                         {"name": "EDGE_DETECT", "external": {"api": "$JS.site-a.API"}}]}
    new, changed = S.merge_source(cfg, "site-b")
    assert changed and [S.source_domain(s) for s in new["sources"]] == [None, "site-a", "site-b"]
    assert cfg["sources"][-1]["external"]["api"] == "$JS.site-a.API"        # input untouched
    again, changed = S.merge_source(new, "site-b")
    assert not changed and again is new
    dropped, changed = S.drop_source(new, "site-a")
    assert changed and [S.source_domain(s) for s in dropped["sources"]] == [None, "site-b"]
    assert S.drop_source(dropped, "nowhere") == (dropped, False)
    fresh = S.new_detect_config("site-b", local=True)
    assert [S.source_domain(s) for s in fresh["sources"]] == [None, "site-b"] and fresh["subjects"] == []


def test_source_states_and_leaf_state():
    info = {"sources": [{"name": "EDGE_DETECT", "lag": 0, "active": 2_500_000_000},
                        {"name": "EDGE_DETECT", "external": {"api": "$JS.site-b.API"}, "lag": 12, "active": -1},
                        {"name": "EDGE_DETECT", "external": {"api": "$JS.site-c.API"}, "active": 900 * 10**9}]}
    st = S.source_states(info)
    assert st[None] == {"lag": 0, "active_s": 2.5, "error": None}
    assert st["site-b"]["active_s"] is None and st["site-b"]["lag"] == 12
    assert S.leaf_state(st[None], set(), "") == "up"
    assert S.leaf_state(st["site-b"], set(), "") == "unknown"
    assert S.leaf_state(st["site-c"], set(), "") == "down"
    assert S.leaf_state(None, set(), "") == "unknown"
    assert S.leaf_state(st["site-c"], {"cvkit-site-c"}, "cvkit-site-c") == "up"     # the monitor wins
    assert S.leaf_state(st[None], {"cvkit-other"}, "cvkit-site-c") == "down"


def test_site_list_merge_and_filter():
    kv = {"site-c": {}, "site-b": {}}
    assert S.merged(["site-a", "site-b"], kv) == ["site-a", "site-b", "site-c"]
    assert S.allowed([], kv) == set()                     # no list in the config: every site, still
    assert S.allowed(["site-a"], kv) == {"site-a", "site-b", "site-c"}


# -- the console API ----------------------------------------------------------------------------------------
class FakeKV:
    def __init__(self):
        self.data = {}

    async def keys(self):
        if not self.data:
            raise RuntimeError("no keys")
        return list(self.data)

    async def get(self, k):
        class E:
            value = self.data[k]
        return E

    async def put(self, k, v):
        self.data[k] = v

    async def delete(self, k):
        self.data.pop(k, None)


class FakeSources:
    calls: list = []

    def __init__(self, nc, stream="DETECT", **_):
        self.stream = stream

    async def info(self):
        return {"config": {"name": self.stream}, "sources": [
            {"name": "EDGE_DETECT", "external": {"api": "$JS.site-b.API"}, "lag": 0, "active": 5 * 10**9}]}

    async def add(self, domain):
        FakeSources.calls.append(("add", domain))
        return "added"

    async def remove(self, domain):
        FakeSources.calls.append(("remove", domain))
        return True


def console(monkeypatch, **cfg):
    from cvkit_verify.console import Console, ConsoleConfig
    monkeypatch.setattr(S, "StreamSources", FakeSources)
    FakeSources.calls = []
    c = Console(ConsoleConfig(nats_monitor="", **cfg))
    c.site_store = S.SiteStore(FakeKV())
    c.nc = c.js = None
    return c


def run(c, fn):
    from aiohttp.test_utils import TestClient, TestServer

    async def go():
        async with TestClient(TestServer(c.app())) as cl:
            return await fn(cl)
    return asyncio.run(go())


def test_new_site_is_listed_before_its_first_event(monkeypatch):
    c = console(monkeypatch, sites=["site-a"])

    async def fn(cl):
        f = await (await cl.get("/api/facets")).json()
        assert f["sites"] == ["site-a"]
        r = await cl.post("/api/admin/sites", json={"name": "site-b", "cidrs": "10.0.20.0/24"})
        assert r.status == 200, await r.text()
        body = await r.json()
        assert body["stream"] == "added" and any(x["name"] == "nats.conf" for x in body["files"])
        f = await (await cl.get("/api/facets")).json()
        assert f["sites"] == ["site-a", "site-b"]
        me = await (await cl.get("/api/me")).json()
        assert me["sites"] == ["site-a", "site-b"] and me["role"] == "owner"
        r = await cl.post("/api/admin/sites", json={"name": "site-b", "cidrs": "10.0.20.0/24"})
        assert r.status == 409                                           # already listed
        r = await cl.post("/api/admin/sites", json={"name": "site-c", "domain": "site-b", "cidrs": "10.0.21.0/24"})
        assert r.status == 409                                           # domain taken
        r = await cl.post("/api/admin/sites", json={"name": "bad name", "cidrs": "10.0.20.0/24"})
        assert r.status == 400
        a = await (await cl.get("/api/admin/sites")).json()
        rows = {s["name"]: s for s in a["sites"]}
        assert rows["site-a"]["from"] == "config" and not rows["site-a"]["removable"]
        assert rows["site-b"]["from"] == "admin" and rows["site-b"]["domain"] == "site-b"
        assert rows["site-b"]["leaf"] == "up" and a["leafs_from"] == "stream"
        r = await cl.delete("/api/admin/sites/site-a")
        assert r.status == 409                                           # in the config file
        r = await cl.delete("/api/admin/sites/site-b")
        assert r.status == 200 and (await r.json())["source_dropped"]
        f = await (await cl.get("/api/facets")).json()
        assert f["sites"] == ["site-a"]
    run(c, fn)
    assert FakeSources.calls == [("add", "site-b"), ("remove", "site-b")]
    # The new site's events are let in, the removed one's aren't (a config list is a filter).
    c.index.add("events.verified.site-b.cam", {"event_id": "x1", "site": "site-b", "camera": "cam"})
    assert "x1" not in c.index.events


def test_adding_a_site_to_an_unfiltered_console_keeps_every_site(monkeypatch):
    c = console(monkeypatch)

    async def fn(cl):
        r = await cl.post("/api/admin/sites", json={"name": "site-b", "mode": "beside", "cidrs": "10.0.20.0/24"})
        assert r.status == 200, await r.text()
        assert "not needed" in (await r.json())["stream"]
    run(c, fn)
    assert FakeSources.calls == []                                       # option a: DETECT already has it
    c.index.add("events.verified.site-z.cam", {"event_id": "z1", "site": "site-z", "camera": "cam"})
    assert "z1" in c.index.events


def test_admin_is_owner_only(monkeypatch):
    for role in ("reviewer", "viewer"):
        c = console(monkeypatch, role=role)

        async def fn(cl):
            for method, path in (("GET", "/api/admin/sites"), ("POST", "/api/admin/sites/preview"),
                                 ("POST", "/api/admin/sites"), ("DELETE", "/api/admin/sites/site-b")):
                r = await cl.request(method, path, json={"name": "site-b", "cidrs": "10.0.20.0/24"})
                assert r.status == 403, (role, method, path, r.status)
            assert (await (await cl.get("/api/me")).json())["role"] == role
        run(c, fn)
    assert FakeSources.calls == []


def test_basic_auth_login_is_owner_by_default_and_users_can_narrow_it(monkeypatch):
    """mode = "basic": a site's one admin login (the proxy's header) is owner, Admin tab included."""
    from cvkit_verify import auth
    c = console(monkeypatch, role="reviewer")
    c.cfg.auth = auth.load({"mode": "basic", "users": {"staff": "reviewer", "guard": {"role": "viewer", "sites": ["x"]}}})

    async def fn(cl):
        admin = {"X-WebAuth-User": "siteadmin"}
        assert (await (await cl.get("/api/me", headers=admin)).json())["role"] == "owner"
        assert (await cl.get("/api/admin/sites", headers=admin)).status == 200
        assert (await cl.post("/api/admin/sites/preview", headers=admin,
                              json={"name": "site-b", "cidrs": "10.0.20.0/24"})).status == 200
        staff = {"X-WebAuth-User": "staff"}
        assert (await (await cl.get("/api/me", headers=staff)).json())["role"] == "reviewer"
        assert (await cl.get("/api/admin/sites", headers=staff)).status == 403
        assert (await cl.put("/api/rules", headers=staff, json={"rules": []})).status == 403
        for h in ({}, {"X-WebAuth-User": ""}):      # not through the proxy: the console's own role
            assert (await (await cl.get("/api/me", headers=h)).json())["role"] == "reviewer"
            assert (await cl.get("/api/admin/sites", headers=h)).status == 403
    run(c, fn)
    c.cfg.auth = auth.load({"mode": "basic", "basic_role": "reviewer"})

    async def fn2(cl):
        assert (await (await cl.get("/api/me", headers={"X-WebAuth-User": "a"})).json())["role"] == "reviewer"
    run(c, fn2)


def test_auth_config_validation(tmp_path):
    from cvkit_verify import console as C
    p = tmp_path / "c.toml"
    p.write_text('[console]\nrole = "reviewer"\n[auth]\nmode = "basic"\n[auth.users]\nstaff = "reviewer"\n')
    cfg = C.load(str(p))
    assert cfg.auth.mode == "basic" and cfg.auth.basic_role == "owner" and cfg.auth.users["staff"].role == "reviewer"
    for bad in ('mode = "magic"', 'mode = "basic"\nbasic_role = "admin"', 'mode = "basic"\nuser_header = "X: y"',
                'mode = "basic"\n[auth.users]\nstaff = "boss"'):
        p.write_text("[auth]\n" + bad + "\n")
        with pytest.raises(ValueError):
            C.load(str(p))


# -- against a real NATS server --------------------------------------------------------------------------------
def nats_server_bin() -> str | None:
    p = os.environ.get("CVKIT_NATS_SERVER") or shutil.which("nats-server")
    return p if p and os.path.isfile(p) else None


@pytest.fixture()
def hub_nats(tmp_path):
    exe = nats_server_bin()
    if not exe:
        pytest.skip("no nats-server (set CVKIT_NATS_SERVER)")
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    conf = tmp_path / "hub.conf"
    conf.write_text(f'listen: 127.0.0.1:{port}\njetstream {{ domain: hub, store_dir: "{tmp_path}/js" }}\n')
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


def test_stream_sources_against_nats(hub_nats):
    import nats

    async def go():
        nc = await nats.connect(hub_nats)
        js = nc.jetstream()
        await js.add_stream(name="EDGE_DETECT", subjects=["events.detect.>", "snapshots.>"])
        src = S.StreamSources(nc, "DETECT")
        assert await src.info() is None
        assert await src.add("site-b") == "created DETECT"
        assert await src.add("site-b") == "already there"
        assert await src.add("site-c") == "added"
        info = await src.info()
        assert [S.source_domain(s) for s in info["config"]["sources"]] == [None, "site-b", "site-c"]
        assert info["config"]["max_age"] == 30 * 86400 * 10**9 and info["config"]["allow_direct"]
        assert await src.remove("site-b") and not await src.remove("site-b")
        info = await src.info()
        assert [S.source_domain(s) for s in info["config"]["sources"]] == [None, "site-c"]
        # the local source carries messages; the KV site list round-trips
        await js.publish("events.detect.hub.cam", b"{}")
        store = await S.SiteStore.open(js)
        assert await store.load() == {}
        await store.put({"name": "site-c", "domain": "site-c"})
        assert (await S.SiteStore.open(js)).kv is not None and (await store.load())["site-c"]["domain"] == "site-c"
        await store.delete("site-c")
        assert await store.load() == {}
        await nc.close()
    asyncio.run(go())


def test_console_add_site_end_to_end_against_nats(hub_nats):
    """The Add button on a real hub: DETECT gets the source, KV gets the site, the picker shows it."""
    import nats
    from aiohttp.test_utils import TestClient, TestServer
    from cvkit_verify.console import Console, ConsoleConfig

    async def go():
        c = Console(ConsoleConfig(nats_url=hub_nats, nats_monitor="", sites=["hub"]))
        c.nc = await nats.connect(hub_nats)
        c.js = c.nc.jetstream()
        c.site_store = await S.SiteStore.open(c.js)
        await c.js.add_stream(name="DETECT", subjects=[])
        async with TestClient(TestServer(c.app())) as cl:
            r = await cl.post("/api/admin/sites", json={"name": "site-b", "hub": "hub.example", "cidrs": "10.0.20.0/24"})
            assert r.status == 200, await r.text()
            assert (await r.json())["stream"] == "added"
            assert (await (await cl.get("/api/facets")).json())["sites"] == ["hub", "site-b"]
            rows = {s["name"]: s for s in (await (await cl.get("/api/admin/sites")).json())["sites"]}
            assert rows["site-b"]["in_detect"] and rows["site-b"]["leaf"] in ("unknown", "down")
            r = await cl.delete("/api/admin/sites/site-b?source=1")
            assert r.status == 200
        info = await S.StreamSources(c.nc, "DETECT").info()
        assert not info["config"].get("sources")
        assert await c.site_store.load() == {}
        await c.nc.close()
    asyncio.run(go())
