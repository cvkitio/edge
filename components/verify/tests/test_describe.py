"""Camera names and descriptions from the vision model: the prompt and answer, a typed name always winning, and
the console's describe routes with a fake model (no OpenRouter, no NATS)."""

from __future__ import annotations

import asyncio
import io
import json
import time

import pytest
from PIL import Image

from cvkit_verify import describe, names


def jpeg(w=1280, h=720) -> bytes:
    b = io.BytesIO()
    Image.new("RGB", (w, h), (60, 90, 120)).save(b, "JPEG")
    return b.getvalue()


# -- prompt and answer ----------------------------------------------------------------------------------------
def test_prompt_sends_one_small_picture_and_no_camera_id():
    m = describe.messages(jpeg())
    assert m[0]["role"] == "system" and "Never identify" in m[0]["content"] and "number" in m[0]["content"]
    imgs = [x for x in m[1]["content"] if x["type"] == "image_url"]
    assert len(imgs) == 1
    import base64
    sent = Image.open(io.BytesIO(base64.b64decode(imgs[0]["image_url"]["url"].split(",", 1)[1])))
    assert sent.width == describe.MAX_WIDTH and sent.height == 432
    assert describe.shrink(jpeg(640, 360)) == describe.shrink(jpeg(640, 360))   # small stills go as they are


def test_parse_cleans_the_answer():
    s = describe.parse("m", 'Sure! {"name": "Camera: campus walkway paths view.", "description": "Outdoor view of paths '
                            'across a lawn. People walk between buildings. A third sentence.", "setting": "Outdoor", '
                            '"light": "dusk"}')
    assert s.ok and s.name == "Campus walkway paths"          # "Camera:" and "view" go, "Campus" stays whole
    assert s.description == "Outdoor view of paths across a lawn. People walk between buildings."
    assert (s.setting, s.light) == ("outdoor", "unknown")
    assert describe.parse("m", '{"name": "car park entrance gate for deliveries"}').name == "Car park entrance gate"
    assert describe.parse("m", '{"name": "Corridor end door and stairs"}').name == "Corridor end door and stairs"
    assert describe.parse("m", '{"name": "Dirt yard with parked vehicles and"}').name == "Dirt yard with parked vehicles"


def test_parse_drops_plate_like_text_and_bad_answers():
    s = describe.parse("m", '{"name": "Car park", "description": "Outdoor car park by a gate. A car with plate ABC123 '
                            'is parked."}')
    assert s.description == "Outdoor car park by a gate."
    assert not describe.parse("m", "no idea").ok
    assert not describe.parse("m", '{"name": ""}').ok
    assert not describe.parse("m", '{"name": "x", ').ok


def test_suggest_reports_cost_and_never_raises(monkeypatch):
    class R:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": '{"name": "Bus station platform", "description": "Indoor."}'}}],
                    "usage": {"cost": 0.0002}}

    class S:
        def post(self, url, json, timeout, headers):
            assert json["model"] == "test/model" and headers["Authorization"] == "Bearer k"
            return R()

    s = describe.suggest("k", "test/model", jpeg(), session=S())
    assert s.ok and s.name == "Bus station platform" and s.cost == 0.0002

    class Down:
        def post(self, *a, **k):
            raise OSError("network down")
    s = describe.suggest("k", "test/model", jpeg(), session=Down())
    assert not s.ok and "network down" in s.error


# -- a typed name always wins -----------------------------------------------------------------------------------
def test_merge_keeps_a_typed_name_unless_applied():
    typed = {"name": "Front door", "name_source": "user", "zone": "kept"}
    rec, took = names.merge(typed, "Lobby entrance", "Indoor lobby.", force=False)
    assert rec["name"] == "Front door" and rec["name_source"] == "user" and not took
    assert rec["description"] == "Indoor lobby." and rec["zone"] == "kept"      # an empty description is filled
    rec2, _ = names.merge({**rec, "description": "Mine."}, "Lobby", "Theirs.", force=False)
    assert rec2["description"] == "Mine."                                        # a typed camera's text stays
    rec3, took = names.merge(rec, "Lobby entrance", "Indoor lobby.", force=True)
    assert rec3["name"] == "Lobby entrance" and rec3["name_source"] == "model" and took


def test_merge_replaces_a_model_name_and_old_records_count_as_typed():
    rec, took = names.merge({"name": "Yard", "name_source": "model"}, "Car park", "Outdoor.", force=False)
    assert rec["name"] == "Car park" and took
    assert names.clean({"name": "Old name"})["name_source"] == "user"          # records from before this change
    rec, _ = names.merge({"name": "Old name"}, "Car park", "", force=False)
    assert rec["name"] == "Old name"


def test_load_all_reads_old_and_new_records():
    kv = KV({"a.x": b'{"name": "Gate"}', "a.y": json.dumps({"name": "", "description": "Outdoor."}).encode(),
             "a.z": b'{"name": ""}', "a.bad": b"nope"})
    info = asyncio.run(names.load_all(kv))
    assert set(info) == {"a.x", "a.y"} and info["a.x"]["name_source"] == "user"
    assert names.names_of(info) == {"a.x": "Gate"} and asyncio.run(names.load(kv)) == {"a.x": "Gate"}


def test_unique_names_within_a_site():
    assert names.unique("Car park", set()) == "Car park"
    assert names.unique("Car park", {"car park"}) == "Car park 2"
    assert names.unique("Car park", {"Car park", "Car park 2"}) == "Car park 3"


# -- routes, with a fake model ----------------------------------------------------------------------------------
class Entry:
    def __init__(self, v):
        self.value = v


class KV:
    def __init__(self, data=None):
        self.data = dict(data or {})

    async def get(self, k):
        if k not in self.data:
            raise KeyError(k)
        return Entry(self.data[k])

    async def put(self, k, v):
        self.data[k] = v

    async def delete(self, k):
        self.data.pop(k, None)

    async def keys(self):
        if not self.data:
            raise RuntimeError("no keys")
        return list(self.data)


class NC:
    is_connected = True

    async def request(self, subject, payload, timeout=5):
        class M:
            data, headers = jpeg(), {"Cvkit-Ts": str(time.time())}
        if subject.endswith(".dead-cam"):
            M.data, M.headers = b"", {"Cvkit-Error": "no recent picture"}
        return M()


def console(role="owner", **cfg):
    from cvkit_verify.console import Console, ConsoleConfig
    c = Console(ConsoleConfig(role=role, describe_model="test/model", **cfg))
    c.nc, c.vkv, c.push_kv, c.kv = NC(), None, KV(), KV()
    c.names_kv = KV({"home.front": json.dumps({"name": "Front door"}).encode()})
    c.cam_info = {"home.front": names.clean({"name": "Front door"})}   # what load_names makes of it
    c.names = names.names_of(c.cam_info)
    c.edge_status[("home", "pi")] = {"_received": time.time(), "cameras": {
        c_: {"state": "playing", "fps": 10} for c_ in ("front", "yard", "drive", "dead-cam")}}
    return c


@pytest.fixture()
def fake_model(monkeypatch):
    calls = []

    def fake(key, model, jpg, **k):
        calls.append(model)
        n = "Car park"
        return describe.Suggestion(model, True, name=n, description=f"Outdoor view of the {n.lower()}.", cost=0.0002)
    monkeypatch.setattr(describe, "suggest", fake)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    return calls


def call(c, method, path, body=None):
    from aiohttp.test_utils import TestClient, TestServer

    async def run():
        async with TestClient(TestServer(c.app())) as cl:
            r = await cl.request(method, path, json=body)
            return r.status, (await r.json() if r.content_type == "application/json" else await r.text())
    return asyncio.run(run())


def test_describe_suggests_without_saving_then_apply_replaces_a_typed_name(fake_model):
    c = console()
    st, d = call(c, "POST", "/api/cameras/home/front/describe")
    assert st == 200 and d["suggestion"]["name"] == "Car park" and d["saved"] is None
    assert c.names["home.front"] == "Front door" and d["name"] == "Front door"   # a suggestion only
    st, d = call(c, "POST", "/api/cameras/home/front/describe?apply=1")
    assert st == 200 and d["name"] == d["saved"]["name"] == "Car park"
    rec = json.loads(c.names_kv.data["home.front"])
    assert rec["name_source"] == "model" and rec["description"] and rec["described_by"] == "test/model"


def test_bulk_names_only_unnamed_cameras_uniquely_and_reports_cost(fake_model):
    c = console()
    st, plan = call(c, "POST", "/api/cameras/describe?dry=1")
    assert st == 200 and plan["count"] == 3 and plan["available"] and plan["cost_estimate"] > 0 and not fake_model
    st, d = call(c, "POST", "/api/cameras/describe")
    assert st == 200 and round(d["cost"], 6) == 0.0004                         # two calls; the dead camera had no still
    assert c.names["home.front"] == "Front door"                               # typed name untouched
    assert sorted([c.names["home.yard"], c.names["home.drive"]]) == ["Car park", "Car park 2"]
    assert [x for x in d["cameras"] if x["camera"] == "dead-cam"][0]["error"].startswith("no picture")
    cams = {x["camera"]: x for x in call(c, "GET", "/api/cameras")[1]["cameras"]}
    assert cams["yard"]["description"].startswith("Outdoor") and cams["yard"]["name_source"] == "model"
    assert cams["front"]["name_source"] == "user"


def test_bulk_stops_at_the_describe_budget(fake_model):
    c = console(describe_max_usd_day=0.0001)
    c.describe_spent = 0.0001
    st, d = call(c, "POST", "/api/cameras/describe")
    assert st == 200 and not fake_model and "budget" in d["stopped"]
    c = console()
    c.verify_status = {"spent_today": 2.0, "budget": 2.0}
    assert "cvkit-verify" in call(c, "POST", "/api/cameras/describe")[1]["stopped"]


def test_typing_a_name_keeps_the_description_and_marks_it_typed(fake_model):
    c = console()
    call(c, "POST", "/api/cameras/home/yard/describe?apply=1")
    st, d = call(c, "PUT", "/api/cameras/home/yard/name", {"name": "Staff car park"})
    assert st == 200 and d["name_source"] == "user" and d["description"].startswith("Outdoor")
    st, d = call(c, "PUT", "/api/cameras/home/yard/name", {"name": "Car park", "source": "model", "description": "Mine."})
    assert d["name_source"] == "model" and json.loads(c.names_kv.data["home.yard"])["description"] == "Mine."
    st, d = call(c, "PUT", "/api/cameras/home/yard/name", {"name": "", "description": ""})
    assert "home.yard" not in c.names_kv.data and d["name"] == "yard"


def test_describe_needs_a_key_and_is_owner_only(fake_model, monkeypatch):
    for role in ("reviewer", "viewer"):
        assert call(console(role), "POST", "/api/cameras/home/yard/describe")[0] == 403
        assert call(console(role), "POST", "/api/cameras/describe?dry=1")[0] == 403
    monkeypatch.delenv("OPENROUTER_API_KEY")
    st, text = call(console(), "POST", "/api/cameras/home/yard/describe")
    assert st == 503 and "OPENROUTER_API_KEY" in text
    assert call(console(), "POST", "/api/cameras/home/dead-cam/describe")[0] == 503


def test_auto_describe_queues_new_unnamed_cameras_once_within_budget(fake_model):
    async def run():
        c = console(auto_describe=True, describe_every_s=0)
        c.describe_queue = asyncio.Queue()
        c.note_seen({"site": "home", "edge": "pi", "cameras": {"front": {"state": "playing", "fps": 10},
                                                                "yard": {"state": "playing", "fps": 10},
                                                                "off": {"state": "stopped"}}})
        c.note_seen({"site": "home", "edge": "pi", "cameras": {"yard": {"state": "playing", "fps": 10}}})
        assert c.describe_queue.qsize() == 1                     # yard only: front has a name, off isn't streaming
        task = asyncio.create_task(c.describe_loop())
        for _ in range(50):
            await asyncio.sleep(0.01)
            if "home.yard" in c.names:
                break
        task.cancel()
        return c
    c = asyncio.run(run())
    assert c.names["home.yard"] == "Car park" and c.cam_info["home.yard"]["name_source"] == "model"
    off = console()                                              # default: off
    off.describe_queue = asyncio.Queue()
    off.note_seen({"site": "home", "edge": "pi", "cameras": {"yard": {"state": "playing", "fps": 10}}})
    assert off.describe_queue.qsize() == 0
