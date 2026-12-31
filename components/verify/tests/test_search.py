"""Event search: documents built from stream messages, the in-memory index, the console's /api/search, the Search tab.

The OpenSearch test runs only when $CVKIT_TEST_OPENSEARCH points at a throwaway OpenSearch 2.x (it creates and deletes
indices under a random prefix), e.g.

  docker run -d -p 9201:9200 -e discovery.type=single-node -e DISABLE_SECURITY_PLUGIN=true \\
      -e OPENSEARCH_JAVA_OPTS="-Xms512m -Xmx512m" opensearchproject/opensearch:2.19.9
  CVKIT_TEST_OPENSEARCH=http://127.0.0.1:9201 pytest -q tests/test_search.py
"""

from __future__ import annotations

import asyncio
import datetime as dt
import itertools
import os
import uuid

import pytest

from cvkit_verify import indexer, search as S

TS = "2026-12-03T07:43:09.955+00:00"


def start(eid="e1", cam="gate", label="car", conf=0.6, ts=TS, site="home"):
    return {"schema": "cvkit.detect.v1", "event_id": eid, "kind": "start", "site": site, "camera": cam, "edge": "pi",
            "model": "yolo", "ts": ts, "first_seen": ts, "last_seen": ts, "duration_s": 0.5, "label": label,
            "confidence": conf, "max_confidence": conf, "bbox": [0.0, 0.7, 0.2, 0.9],
            "mv": {"travel": 0.8, "eff": 0.9, "sway": 0.1},
            "snapshot": {"subject": f"snapshots.{site}.{cam}.{eid}", "bytes": 1000}}


def end(eid="e1", **kw):
    d = start(eid, **kw)
    d.update(kind="end", ts="2026-12-03T07:43:15+00:00", last_seen="2026-12-03T07:43:15+00:00", duration_s=5.1,
             max_confidence=0.81)
    return d


def verified(eid="e1", cam="gate", real=True, label="vehicle", desc="A white ute towing a trailer stops at the gate.",
             ts=TS, site="home", others=None, claim="car"):
    return {"schema": "cvkit.verified.v1", "event_id": eid, "site": site, "camera": cam, "edge": "pi", "ts": ts,
            "claim": {"label": claim, "confidence": 0.6, "bbox": [0.0, 0.7, 0.2, 0.9], "model": "yolo"},
            "status": "verified", "reason": "", "real": real,
            "verdict": {"real": real, "label": label, "people": 0, "confidence": 0.9, "description": desc,
                        **({"others": others} if others else {})},
            "model": "test/model", "cost": 0.0002, "snapshot": {"subject": f"snapshots.{site}.{cam}.{eid}"}}


def alert(eid="e1", cam="gate", site="home"):
    return {"schema": "cvkit.alert.v1", "rule": "vehicle after hours", "site": site, "cameras": [cam], "label": "vehicle",
            "text": "18:43 A white ute at the gate", "event_id": eid, "ts": TS, "sinks": []}


CLIP = {"schema": "cvkit.clip.v1", "site": "home", "camera": "gate", "events": ["e1"], "start": 1796283780.0,
        "end": 1796283800.0, "source": "main", "file": "home/gate/x.mp4"}
MSGS = [("events.detect.home.gate", start()), ("events.detect.home.gate", end()),
        ("events.verified.home.gate", verified()), ("alerts.home.gate", alert())]


def run(coro):
    return asyncio.run(coro)


async def feed(index, msgs, b=None):
    b = b or indexer.Builder()
    for subj, doc in msgs:
        await index.upsert(b.ops(subj, doc))
    return b


# -- documents ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("order", list(itertools.permutations(range(4))))
def test_same_document_whatever_order_the_streams_arrive_in(order):
    ix = S.MemoryIndex()
    run(feed(ix, [MSGS[i] for i in order]))
    assert run(ix.count()) == 1
    month, d = ix.docs["events"]["e1"]
    assert month == "2026.12"
    assert d["claim_label"] == "car" and d["verdict_label"] == "vehicle" and d["real"] is True
    assert d["description"].startswith("A white ute") and d["alert_rule"] == "vehicle after hours"
    assert d["ts"] == TS and d["box_where"] == "bottom left" and d["box_area"] == pytest.approx(0.04)
    r = S.row(d)
    assert r["state"] == "alert" and r["verdict"]["description"].startswith("A white ute")
    assert r["claim"]["label"] == "car" and r["alert"]["rule"] == "vehicle after hours"


def test_clip_and_review_update_only_existing_events():
    ix = S.MemoryIndex()
    b = run(feed(ix, MSGS[:1]))
    run(ix.upsert(b.ops("events.clip.home.gate", {**CLIP, "events": ["e1", "never-seen"]})))
    run(ix.upsert([indexer.review_op("e1", b'{"mark": "correct", "note": "the neighbour", "tags": ["ute"]}'),
                   indexer.review_op("nope", b'{"mark": "correct"}')]))
    assert run(ix.count()) == 1
    d = ix.docs["events"]["e1"][1]
    assert d["clip_file"] == "home/gate/x.mp4" and d["review_mark"] == "correct" and d["tags"] == ["ute"]
    run(ix.upsert([indexer.review_op("e1", None)]))      # mark deleted in the console
    assert ix.docs["events"]["e1"][1]["review_mark"] is None


def test_edge_only_event_is_a_detected_row():
    ix = S.MemoryIndex()
    run(feed(ix, MSGS[:2]))
    r = S.row(ix.docs["events"]["e1"][1])
    assert r["state"] == "edge" and r["claim"]["label"] == "car" and r["claim"]["confidence"] == 0.81


def test_gate_episode_and_ignored_messages():
    b = indexer.Builder()
    close = {"schema": "cvkit.motion.v1", "site": "s", "camera": "c", "edge": "pi", "kind": "close",
             "ts": 1796283800.5, "open_s": 3.5, "mode": "on", "mv": {"frames": 40, "max_travel": 57, "mean_sway": 12.5}}
    (op,) = b.ops("events.motion.s.c", close)
    assert op.kind == "gates" and op.fields["open_s"] == 3.5 and op.fields["mv_max_travel"] == 57
    assert op.fields["ts"] < op.fields["closed"]
    assert b.ops("events.motion.s.c", {**close, "kind": "open"}) == []
    assert b.ops("snapshots.s.c.e1", {}) == [] and b.ops("events.detect.s.c", {"kind": "start"}) == []


def test_months_and_retention():
    assert S.month_of("2026-01-31T23:30:00-05:00") == "2026.02"       # UTC month
    assert S.month_of(1796283800) == "2026.12" and S.month_of("junk") is None
    now = dt.datetime(2026, 12, 17, tzinfo=dt.timezone.utc)
    assert S.oldest_kept(now) == "2025.12" and S.oldest_kept(dt.datetime(2026, 1, 2), 13) == "2025.01"
    ix = S.MemoryIndex()
    run(feed(ix, [("events.detect.home.gate", start("old", ts="2025-10-01T00:00:00+00:00")),
                  ("events.detect.home.gate", start("new"))]))
    assert run(ix.drop_before("2025.12")) == ["events-2025.10"]
    assert list(ix.docs["events"]) == ["new"]


# -- queries -----------------------------------------------------------------------------------------------------
def sample_index():
    ix = S.MemoryIndex()
    run(feed(ix, [
        ("events.detect.home.gate", start("e1")), ("events.verified.home.gate", verified("e1")),
        ("alerts.home.gate", alert("e1")),
        ("events.detect.home.door", start("e2", cam="door", label="person", ts="2026-12-04T01:00:00+00:00")),
        ("events.verified.home.door", verified("e2", cam="door", label="person", desc="A man in a hi-vis vest at the door.",
                                               ts="2026-12-04T01:00:00+00:00", others={"animal": 1}, claim="person")),
        ("events.detect.home.yard", start("e3", cam="yard", label="person", ts="2026-12-05T01:00:00+00:00")),
        ("events.verified.home.yard", verified("e3", cam="yard", real=False, label="none",
                                               desc="A yellow step ladder against the wall, not a person.",
                                               ts="2026-12-05T01:00:00+00:00", claim="person")),
        ("events.detect.other.far", start("e4", cam="far", site="other", label="person", ts="2026-12-06T01:00:00+00:00")),
    ]))
    return ix


def ids(ix, **kw):
    return [d["event_id"] for d in run(ix.search(S.Query(**kw))).docs]


def test_filters_and_text():
    ix = sample_index()
    assert ids(ix) == ["e4", "e3", "e2", "e1"]                      # newest first
    assert ids(ix, q="ladder") == ["e3"] and ids(ix, q="white ute") == ["e1"] and ids(ix, q="ute ladder") == []
    assert ids(ix, label="person") == ["e4", "e3", "e2"]            # the edge's label or the model's
    assert ids(ix, label="animal") == ["e2"]                         # seen elsewhere in the frame
    assert ids(ix, state="alert") == ["e1"] and ids(ix, state="real") == ["e2", "e1"]
    assert ids(ix, state="rejected") == ["e3"] and ids(ix, state="edge") == ["e4"]
    assert ids(ix, site="home", camera="door") == ["e2"]
    assert ids(ix, since="2026-12-04T00:00:00+00:00", until="2026-12-05T12:00:00+00:00") == ["e3", "e2"]
    assert ids(ix, sites={"other"}) == ["e4"] and ids(ix, sites=set()) == []
    assert ids(ix, review="none") == ["e4", "e3", "e2", "e1"]
    r = run(ix.search(S.Query(size=2, page=2)))
    assert [d["event_id"] for d in r.docs] == ["e2", "e1"] and r.total == 4


def test_query_from_params_clamps():
    q = S.query_from({"q": " ute ", "page": "0", "limit": "9999", "from": "2026-12-01", "status": "real"}, None)
    assert q.q == "ute" and q.page == 1 and q.size == S.MAX_PAGE and q.since == "2026-12-01" and q.state == "real"
    assert S.query_from({"page": "x"}, {"a"}).page == 1


def test_opensearch_body_has_every_filter():
    b = S.OpenSearchIndex("http://x").body(S.Query(q="ute", label="person", state="unverified", review="none",
                                                   sites={"home"}, since="a", until="b", page=3, size=10))
    flt, mn = b["query"]["bool"]["filter"], b["query"]["bool"]["must_not"]
    assert {"terms": {"site": ["home"]}} in flt and {"range": {"ts": {"gte": "a", "lte": "b"}}} in flt
    assert {"exists": {"field": "review_mark"}} in mn and {"exists": {"field": "real"}} in mn
    assert b["from"] == 20 and b["sort"][0] == "_score"
    assert S.OpenSearchIndex("http://x").body(S.Query())["sort"][0] == {"ts": {"order": "desc", "unmapped_type": "date"}}


# -- the console's route -------------------------------------------------------------------------------------------
def console_client(index, **cfg):
    from aiohttp.test_utils import TestClient, TestServer
    from cvkit_verify import auth
    from cvkit_verify.console import Console, ConsoleConfig
    c = Console(ConsoleConfig(**cfg))
    c.cfg.auth = auth.load({"mode": "basic", "users": {"limited": {"role": "viewer", "sites": ["other"]}}})
    c.names = {"home.gate": "Front gate"}
    os.environ.pop("CVKIT_SEARCH_URL", None)
    import cvkit_verify.search as smod
    orig = smod.from_env
    smod.from_env = lambda env=None: index
    try:
        app = c.app()
    finally:
        smod.from_env = orig
    return c, TestClient(TestServer(app))


async def get(client, path, user="owner"):
    r = await client.get(path, headers={"X-WebAuth-User": user})
    return r.status, (await r.json() if r.content_type == "application/json" else await r.text())


def test_api_search_off_without_an_index():
    async def go():
        _, cl = console_client(None)
        async with cl:
            assert (await get(cl, "/api/search?q=x"))[0] == 404
            assert (await get(cl, "/api/search/status"))[0] == 404
    run(go())


def test_api_search_shape_and_site_rules():
    ix1, ix2 = sample_index(), sample_index()

    async def go():
        c, cl = console_client(ix1)
        c.reviews = {"e2": {"mark": "false_alarm", "note": "", "tags": []}}
        async with cl:
            st, d = await get(cl, "/api/search?q=ute")
            assert st == 200 and d["total"] == 1 and not d["more"]
            e = d["events"][0]
            assert e["event_id"] == "e1" and e["state"] == "alert" and e["camera_name"] == "Front gate"
            assert e["claim"]["label"] == "car" and e["verdict"]["description"]   # what card() needs
            st, d = await get(cl, "/api/search?label=person&limit=1")
            assert d["total"] == 3 and d["more"] and d["page"] == 1
            assert [x["review"]["mark"] for x in (await get(cl, "/api/search?camera=door"))[1]["events"]] == ["false_alarm"]
            # a person limited to one site sees only that site's events, and can't name another
            st, d = await get(cl, "/api/search", user="limited")
            assert st == 200 and [x["event_id"] for x in d["events"]] == ["e4"]
            assert (await get(cl, "/api/search?site=home", user="limited"))[0] == 404
            assert (await get(cl, "/api/search/status"))[1] == {"enabled": True, "events": 4}
        # the console's own site list limits search too, like /api/events
        c2, cl2 = console_client(ix2, sites=["home"])
        async with cl2:
            st, d = await get(cl2, "/api/search")
            assert {x["site"] for x in d["events"]} == {"home"}
    run(go())


def test_api_search_503_when_the_index_is_down():
    class Down(S.MemoryIndex):
        async def search(self, q):
            raise S.SearchUnavailable("connection refused")

    async def go():
        _, cl = console_client(Down())
        async with cl:
            assert (await get(cl, "/api/search?q=x"))[0] == 503
    run(go())


# -- the Search tab (headless Chromium, like test_console_ui.py) -----------------------------------------------------
def test_search_tab(monkeypatch):
    ui = pytest.importorskip("tests.test_console_ui")    # skips without Playwright and Chromium
    import cvkit_verify.search as smod
    ix = sample_index()
    monkeypatch.setattr(smod, "from_env", lambda env=None: ix)
    c = ui.make_console()
    loop, url = ui.serve(c)
    try:
        with ui.pw.sync_playwright() as p:
            b = p.chromium.launch(executable_path=ui.CHROME, args=["--no-sandbox"])
            pg = b.new_page(viewport={"width": 1280, "height": 900})
            errors = []
            pg.on("pageerror", lambda e: errors.append(str(e)))
            pg.goto(url + "/#search")
            pg.wait_for_selector("#search .ev")
            assert pg.locator('nav button[data-tab="search"]').is_visible()
            assert pg.locator("#s-grid .ev").count() == 4
            pg.fill("#s-q", "ladder")
            pg.wait_for_function("document.querySelectorAll('#s-grid .ev').length === 1")
            assert "step ladder" in pg.locator("#s-grid").inner_text()
            assert "1 match" in pg.locator("#s-count").inner_text()
            pg.locator("#s-grid .ev").first.click()                         # the usual event dialog opens
            pg.wait_for_selector("#dlg[open]")
            assert "e3" in pg.locator("#d-kv").inner_text()
            b.close()
            assert not errors, errors
    finally:
        loop.call_soon_threadsafe(loop.stop)


def test_search_tab_hidden_without_search():
    ui = pytest.importorskip("tests.test_console_ui")
    c = ui.make_console()
    loop, url = ui.serve(c)
    try:
        with ui.pw.sync_playwright() as p:
            b = p.chromium.launch(executable_path=ui.CHROME, args=["--no-sandbox"])
            pg = b.new_page()
            pg.goto(url + "/#search")                                     # falls back to Events
            pg.wait_for_selector("#events .ev")
            assert not pg.locator('nav button[data-tab="search"]').is_visible()
            b.close()
    finally:
        loop.call_soon_threadsafe(loop.stop)


# -- a real OpenSearch -------------------------------------------------------------------------------------------
@pytest.mark.skipif(not os.environ.get("CVKIT_TEST_OPENSEARCH"), reason="set CVKIT_TEST_OPENSEARCH to an OpenSearch URL")
def test_opensearch_backend_matches_memory():
    mem = sample_index()

    async def go():
        ix = S.OpenSearchIndex(os.environ["CVKIT_TEST_OPENSEARCH"], prefix=f"t{uuid.uuid4().hex[:8]}")
        try:
            await ix.ensure()
            b = indexer.Builder()
            for kind in S.KINDS:
                ops = [S.Op(kind, i, m, d) for i, (m, d) in mem.docs[kind].items()]
                await ix.upsert(ops)
            await ix.upsert(b.ops("events.clip.home.gate", CLIP))          # month unknown: located by id
            for i in (ix, mem):
                await i.upsert([indexer.review_op("e3", b'{"mark": "false_alarm"}')])
            await ix._req("POST", f"/{ix.pattern('events')}/_refresh")
            assert await ix.count() == 4
            for kw in ({}, {"q": "ladder"}, {"q": "white ute"}, {"q": "utes"}, {"label": "person"}, {"label": "animal"},
                       {"state": "alert"}, {"state": "real"}, {"state": "rejected"}, {"state": "edge"},
                       {"sites": {"other"}}, {"review": "none"}, {"review": "false_alarm"},
                       {"since": "2026-12-04T00:00:00+00:00", "until": "2026-12-05T12:00:00+00:00"}):
                got = [d["event_id"] for d in (await ix.search(S.Query(**kw))).docs]
                want = [d["event_id"] for d in (await mem.search(S.Query(**kw))).docs]
                if kw.get("q") == "utes":
                    want = ["e1"]                                        # English stemming: OpenSearch only
                assert got == want, kw
            src = (await ix.search(S.Query(q="ute"))).docs[0]
            assert src["clip_file"] == "home/gate/x.mp4" and S.row(src)["state"] == "alert"
            assert await ix.drop_before("2099.01") and await ix.count() == 0
        finally:
            await ix._req("DELETE", f"/{ix.prefix}-*", ok=(200, 404))
            await ix.close()
    run(go())
