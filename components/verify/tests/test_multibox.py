"""Multi-box checks: every box of a window in one call, each event with its own verdict."""

import asyncio
import base64
import io
import json
import re

from PIL import Image

from cvkit_verify import alerts, service, subjects as sl, vision
from cvkit_verify.alerts import Alerter, Rule, summarise


def jpeg(w=960, h=540, colour=(120, 120, 120)):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), colour).save(buf, "JPEG")
    return buf.getvalue()


def img(data_url: str) -> Image.Image:
    return Image.open(io.BytesIO(base64.b64decode(data_url.split(",", 1)[1]))).convert("RGB")


# -- drawing and prompt ----------------------------------------------------------------------------------------------

def test_draw_boxes_numbers_each_box_in_magenta():
    out = Image.open(io.BytesIO(vision.draw_boxes(jpeg(), [(1, [0.1, 0.3, 0.3, 0.8], False),
                                                           (2, [0.6, 0.0, 0.9, 0.5], True)]))).convert("RGB")
    assert out.size == (960, 540)

    def magenta(x, y):
        r, g, b = out.getpixel((x, y))
        return r > 180 and b > 180 and g < 90

    assert magenta(int(0.2 * 960), int(0.8 * 540))                     # box 1's bottom edge
    # box 2 touches the top: its tag goes under the box, so the frame's top-left of box 2 isn't covered by a tag
    tag2 = [(x, y) for x in range(int(0.6 * 960), int(0.6 * 960) + 30) for y in range(int(0.5 * 540), int(0.5 * 540) + 40)
            if magenta(x, y)]
    assert len(tag2) > 100
    # dashed: some of box 2's top edge is not drawn
    top = [magenta(x, 1) for x in range(int(0.65 * 960), int(0.85 * 960))]
    assert any(top) and not all(top)


def test_crop_sheet_layout_and_size():
    for n, size in ((1, (448, 448)), (2, (772, 384)), (3, (644, 644)), (5, (872, 580)), (8, (776, 776))):
        sheet = Image.open(io.BytesIO(vision.crop_sheet([(i + 1, jpeg(), [0.1, 0.1, 0.2, 0.3]) for i in range(n)])))
        assert sheet.size == size, n


def test_messages_multi_lists_every_box_and_sends_frames_then_one_sheet():
    a = [vision.Box("e1", "person", 0.9, [0.1, 0.1, 0.2, 0.4]),
         vision.Box("e2", "car", 0.7, [0.5, 0.5, 0.8, 0.8], dt_s=2.3)]
    b = [vision.Box("e3", "person", 0.6, [0.3, 0.3, 0.4, 0.6], jpeg=jpeg(colour=(0, 0, 0)))]
    claim = vision.Claim("", 0, [0, 0, 1, 1], questions={"Delivery": "a delivery van"},
                         subjects=[{"name": "Bella", "refs": [jpeg(32, 32)]}])
    m = vision.messages_multi([vision.Frame("camA", jpeg(), a), vision.Frame("camB", jpeg(), b)], claim)
    assert m[0]["content"] == vision.SYSTEM_MULTI
    parts = m[1]["content"]
    assert [p["type"] for p in parts] == ["text", "image_url", "image_url", "image_url", "image_url"]
    text = parts[0]["text"]
    assert "Images 1-2 are the full frames, image 3 the sheet of crops" in text
    assert "- 1: person (score 0.90) on camera camA (image 1)" in text
    assert "- 2: car (score 0.70) on camera camA (image 1), 2.3 s from the frame (dashed)" in text
    assert "- 3: person (score 0.60) on camera camB (image 2)" in text
    assert "each box" in text and "w1: a delivery van" in text and "from image 4 on" in text
    assert img(parts[3]["image_url"]["url"]).size == (644, 644)          # 3 crops on one sheet
    # one box, one frame: two images, like the one-box call
    m1 = vision.messages_multi([vision.Frame("camA", jpeg(), a[:1])])
    assert [p["type"] for p in m1[1]["content"]] == ["text", "image_url", "image_url"]
    assert "Image 1 is the full frame" in m1[1]["content"][0]["text"]


def test_one_box_prompt_is_unchanged_for_the_benchmark():
    claim = vision.Claim("person", 0.6, [0.1, 0.1, 0.2, 0.3], "cam", questions={"r": "a possum"},
                         subjects=[{"name": "Bella", "refs": [jpeg(32, 32)]}])
    text = vision.messages(jpeg(), claim)[1]["content"][0]["text"]
    assert "in or right around the box? Put their ids in \"matches\"" in text
    assert "The pictures after image 2 show them" in text and "Add to the JSON" in text


# -- parsing ---------------------------------------------------------------------------------------------------------

def test_parse_multi_full_answer_with_watch_list_and_subjects():
    claim = vision.Claim("", 0, [0, 0, 1, 1], questions={"Delivery": "a delivery van"},
                         subjects=[{"name": "My car", "refs": []}])
    mv = vision.parse_multi("m", json.dumps({
        "boxes": [{"id": 1, "real": True, "label": "person", "confidence": 0.9, "description": "man in blue"},
                  {"id": 2, "real": False, "label": "none", "confidence": 0.8, "description": "a ladder"},
                  {"id": 3, "real": True, "label": "car", "confidence": 0.95, "description": "white van",
                   "detail": "white van", "matches": ["w1"], "subject": "my car"}],
        "people": 1, "others": {"animal": 2, "kinds": ["2 dogs"]}, "description": "A man walks past a van."}), 3, claim)
    assert mv.ok and sorted(mv.boxes) == [1, 2, 3]
    assert mv.boxes[1].real and mv.boxes[1].label == "person" and mv.boxes[1].description == "man in blue"
    assert not mv.boxes[2].real and mv.boxes[3].label == "vehicle"
    assert mv.boxes[3].matches == ["a delivery van"] and mv.boxes[3].answers == {"Delivery": True}
    assert mv.boxes[1].answers == {"Delivery": False} and mv.boxes[3].subject == "My car"
    assert mv.people == 1 and mv.others == {"animal": 2, "kinds": ["2 dogs"]}


def test_parse_multi_partial_and_mislabelled_answers():
    # only box 1 answered: 2 and 3 are missing, not guessed
    mv = vision.parse_multi("m", '{"boxes": [{"id": 1, "real": true, "label": "person"}]}', 3)
    assert mv.ok and sorted(mv.boxes) == [1]
    # ids out of range, duplicated, or junk are dropped; "box 2" and "#3" are read
    mv = vision.parse_multi("m", json.dumps({"boxes": [
        {"id": 0, "real": True}, {"id": 9, "real": True}, {"id": "box 2", "real": True, "label": "person"},
        {"id": "#3", "real": False}, {"id": "box 2", "real": False}, {"id": True, "real": True}, "junk"]}), 3)
    assert sorted(mv.boxes) == [2, 3] and mv.boxes[2].real and not mv.boxes[3].real
    # an object keyed by number
    mv = vision.parse_multi("m", '{"boxes": {"1": {"real": false}, "2": {"real": true, "label": "dog"}}}', 2)
    assert not mv.boxes[1].real and mv.boxes[2].label == "animal"
    # entries without ids, exactly one per box: taken in order; with the wrong count they can't be placed
    mv = vision.parse_multi("m", '{"boxes": [{"real": true}, {"real": false}]}', 2)
    assert mv.boxes[1].real and not mv.boxes[2].real
    assert not vision.parse_multi("m", '{"boxes": [{"real": true}]}', 2).ok
    # a plain one-box answer counts for a single box
    mv = vision.parse_multi("m", '{"real": true, "label": "person", "description": "x"}', 1)
    assert mv.ok and mv.boxes[1].real
    # a bad number in one box keeps its verdict
    mv = vision.parse_multi("m", '{"people": "lots", "boxes": [{"id": 1, "real": true, "confidence": "high"}]}', 1)
    assert mv.ok and mv.boxes[1].real and mv.boxes[1].confidence == 0 and mv.people == 0
    # a box without a description gets the frame's
    mv = vision.parse_multi("m", '{"description": "all quiet", "boxes": [{"id": 1, "real": false}]}', 1)
    assert mv.boxes[1].description == "all quiet"


def test_parse_multi_takes_the_first_object_when_more_follow():
    text = '{"boxes": [{"id": 1, "real": true, "label": "person"}]}\n{"boxes": [{"id": 1, "real": false}]}'
    mv = vision.parse_multi("m", text, 1)
    assert mv.ok and mv.boxes[1].real
    assert vision.parse("m", '{"real": true, "label": "person"} (note: {unsure})').real


def test_parse_multi_garbled():
    for text in ("I can't see the image", "", '{"boxes": [', '["a"]', '{"boxes": []}', '{"boxes": "none"}'):
        mv = vision.parse_multi("m", text, 2)
        assert not mv.ok and mv.error and mv.boxes == {}, text


# -- rules per box ---------------------------------------------------------------------------------------------------

def item(label="person", camera="cam", **kw):
    return {"camera": camera, "label": label, "confidence": 0.9, "verified": True, "checked": True, **kw}


def test_decide_many_one_alert_per_rule_covering_every_matching_box():
    a = Alerter([Rule(name="people", labels=["person"]), Rule(name="cars", labels=["vehicle"])])
    fired, whys = a.decide_many("s.cam", [item(), {"skip": True}, item("vehicle"), item()], "s")
    assert [(r.name, idx) for r, idx in fired] == [("people", [0, 3]), ("cars", [2])]
    assert whys == [None, None, None, None]
    fired, whys = a.decide_many("s.cam", [item()], "s")            # next window: cooling down
    assert fired == [] and whys[0]["by"] == "cooldown"


def test_decide_many_ignored_subject_left_out_others_alert():
    a = Alerter([Rule(name="cars", labels=["vehicle"])])
    fired, whys = a.decide_many("s.cam", [item("vehicle", subject="My car"), item("vehicle")], "s", {"my car"})
    assert [(r.name, idx) for r, idx in fired] == [("cars", [1])]
    assert whys[0] == {"by": "subject", "rule": "cars", "subject": "My car"} and whys[1] is None


def test_decide_many_two_watched_vans_in_one_window_both_arrive():
    r = Rule(name="Delivery", labels=["vehicle"], watch_for="a delivery van", cooldown_s=0)
    a = Alerter([r])
    yes = {"Delivery": True}
    fired, _ = a.decide_many("s.cam", [item("vehicle", answers=yes), item("vehicle", answers=yes)], "s")
    assert [idx for _, idx in fired] == [[0, 1]]
    fired, whys = a.decide_many("s.cam", [item("vehicle", answers=yes)], "s")   # still there: not again
    assert fired == [] and whys[0]["by"] == "seen"


def test_decide_is_decide_many_with_one_box():
    a = Alerter([Rule(labels=["person"], cooldown_s=300)])
    assert a.decide("cam", "g", "person", 0.9, True) == (a.rules[0], None)
    assert a.decide("cam", "g", "person", 0.9, True) == (None, {"by": "cooldown", "rule": "detection"})


def test_summarise():
    assert summarise([("person", None, ""), ("person", None, "man"), ("vehicle", None, "white van")]) == \
        "2 people and a white van"
    assert summarise([("vehicle", None, "white van")]) == "white van"
    assert summarise([("animal", None, "")]) == "animal"
    assert summarise([("person", "Bella", ""), ("animal", None, "possum"), ("animal", None, "")]) == \
        "Bella and 2 animals"
    assert summarise([("person", None, ""), ("vehicle", None, "")]) == "a person and a vehicle"
    assert summarise([("animal", None, "owl"), ("vehicle", None, "")]) == "an owl and a vehicle"


# -- the service, end to end with a fake model -----------------------------------------------------------------------

class FakeJS:
    def __init__(self, missing=()):
        self.published, self.missing = [], set(missing)

    async def get_last_msg(self, stream, subject, direct=False):
        if subject.rsplit(".", 1)[-1] in self.missing:
            raise KeyError(subject)
        return type("M", (), {"data": jpeg()})()

    async def publish(self, subject, data, headers=None):
        self.published.append((subject, json.loads(data)))

    def verified(self):
        return {d["event_id"]: d for s, d in self.published if s.startswith("events.verified.")}

    def alerts(self):
        return [d for s, d in self.published if s.startswith("alerts.")]


def start(cam, label, conf, eid, ts="2026-11-26T00:11:27.182+00:00", site="site1"):
    return {"kind": "start", "site": site, "camera": cam, "label": label, "max_confidence": conf,
            "bbox": [0.1, 0.1, 0.2, 0.3], "event_id": eid, "ts": ts,
            "snapshot": {"subject": f"snapshots.{site}.{cam}.{eid}"}}


class Model:
    """Answers multi-box calls with ``answer(boxes) -> dict`` (boxes: [(n, label)] from the prompt) and one-box calls
    with ``single(claim_text) -> dict``."""

    def __init__(self, answer, single=None, cost=0.001, fail_models=()):
        self.answer, self.single, self.cost, self.fail = answer, single, cost, set(fail_models)
        self.calls = []

    def __call__(self, key, model, msgs, timeout, max_tokens, session, extra=None):
        multi = msgs[0]["content"] == vision.SYSTEM_MULTI
        text = msgs[1]["content"][0]["text"]
        images = sum(p["type"] == "image_url" for p in msgs[1]["content"])
        self.calls.append({"model": model, "multi": multi, "text": text, "images": images, "extra": extra or {}})
        usage = {"cost": self.cost, "prompt_tokens": 1500, "completion_tokens": 120}
        if model in self.fail:
            return "garbled", usage, 1.0, ""
        if multi:
            boxes = [(int(n), lab) for n, lab in re.findall(r"^- (\d+): (\w+)", text, re.M)]
            return json.dumps(self.answer(boxes)), usage, 2.0, ""
        return json.dumps(self.single(text)), usage, 1.0, ""


def verifier(monkeypatch, model, **cfg):
    v = service.Verifier(service.Config(**{"rules": [Rule(name="people", labels=["person"]),
                                                     Rule(name="vehicles", labels=["vehicle"])], **cfg}))
    v.key = "k"
    monkeypatch.setattr(vision, "_post", model)
    pushed = []
    monkeypatch.setattr(alerts.Alerter, "push", lambda self, title, text, jpg, doc: pushed.append((title, text)) or [])
    return v, pushed


def real_unless_vest(boxes):
    return {"description": "Two people walk past a white van.", "people": 2,
            "others": {"animal": 0, "kinds": []},
            "boxes": [{"id": n, "real": lab != "person" or n != 2, "label": "none" if (lab == "person" and n == 2) else lab,
                       "confidence": 0.9, "description": f"box {n}",
                       "detail": "white van" if lab == "car" else ""} for n, lab in boxes]}


def test_every_box_in_one_call_with_its_own_verdict_and_one_alert_per_rule(monkeypatch):
    model = Model(real_unless_vest)
    v, pushed = verifier(monkeypatch, model)
    js = FakeJS()
    batch = [start("camA", "person", 0.9, "p1"), start("camA", "person", 0.8, "vest"),
             start("camA", "car", 0.7, "van"), start("camA", "person", 0.6, "p2")]
    asyncio.run(v.process(js, batch))
    assert len(model.calls) == 1 and model.calls[0]["multi"] and model.calls[0]["images"] == 2
    ver = js.verified()
    assert [ver[e]["real"] for e in ("p1", "vest", "van", "p2")] == [True, False, True, True]
    assert all(ver[e]["dedupe_of"] is None and ver[e]["status"] == "verified" for e in ver)
    ids = {ver[e]["call_id"] for e in ver}
    assert len(ids) == 1 and None not in ids
    assert ver["p1"]["cost"] == 0.001 and all(ver[e]["cost"] == 0 for e in ("vest", "van", "p2"))
    assert sorted(ver["van"]["checked_together"]) == ["p1", "p2", "vest"]
    assert ver["van"]["call"] == {"boxes": 4, "tokens_in": 1500, "tokens_out": 120, "cost": 0.001}
    assert ver["p2"]["verdict"]["description"] == "box 4" and ver["van"]["verdict"]["detail"] == "white van"
    al = js.alerts()
    assert [a["rule"] for a in al] == ["people", "vehicles"]
    assert al[0]["event_ids"] == ["p1", "p2"] and al[0]["title"] == "cvkit site1: 2 people on camA"
    assert al[1]["title"] == "cvkit site1: white van on camA"
    assert "Two people walk past a white van." in al[0]["text"]
    assert v.spent == 0.001 and v.stats["calls"] == 1


def test_skipped_box_gets_a_one_box_check_or_goes_unverified(monkeypatch):
    def only_first(boxes):
        return {"boxes": [{"id": 1, "real": True, "label": "person", "confidence": 0.9}]}
    model = Model(only_first, single=lambda text: {"real": True, "label": "person", "confidence": 0.8,
                                                   "description": "a second person"}, cost=0.002)
    v, _ = verifier(monkeypatch, model)
    js = FakeJS()
    asyncio.run(v.process(js, [start("camA", "person", 0.9, "a"), start("camA", "person", 0.5, "b")]))
    assert [c["multi"] for c in model.calls] == [True, False]
    ver = js.verified()
    assert ver["b"]["real"] is True and ver["b"]["verdict"]["description"] == "a second person"
    assert ver["b"]["cost"] == 0.002 and "call_id" not in ver["b"] and ver["a"]["checked_together"] == []
    # no checks left: unverified, and rules with unverified = true still alert
    model.calls.clear()
    v, pushed = verifier(monkeypatch, model, max_checks_per_group=1)
    js = FakeJS()
    asyncio.run(v.process(js, [start("camA", "person", 0.9, "a"), start("camA", "car", 0.5, "b")]))
    assert len(model.calls) == 1
    ver = js.verified()
    assert ver["b"]["status"] == "unverified" and ver["b"]["reason"] == "the model skipped this box"
    assert {a["rule"] for a in js.alerts()} == {"people", "vehicles"}
    assert next(a for a in js.alerts() if a["rule"] == "vehicles")["title"].endswith("(unverified)")


def test_garbled_answer_goes_to_the_fallback_then_unverified(monkeypatch):
    model = Model(real_unless_vest, fail_models={"bad/model"})
    v, _ = verifier(monkeypatch, model, fallback="good/model")
    v.model = "bad/model"
    js = FakeJS()
    asyncio.run(v.process(js, [start("camA", "person", 0.9, "a"), start("camA", "person", 0.8, "b")]))
    assert [c["model"] for c in model.calls] == ["bad/model", "good/model"]
    ver = js.verified()
    assert ver["a"]["model"] == "good/model" and ver["a"]["fallback_from"] == "bad/model"
    assert ver["a"]["cost"] == 0.002                      # both calls
    model2 = Model(real_unless_vest, fail_models={"bad/model", "worse/model"})
    v, _ = verifier(monkeypatch, model2, fallback="worse/model")
    v.model = "bad/model"
    js = FakeJS()
    asyncio.run(v.process(js, [start("camA", "person", 0.9, "a"), start("camA", "person", 0.8, "b")]))
    ver = js.verified()
    assert {ver[e]["status"] for e in ver} == {"unverified"} and ver["a"]["reason"] == "no JSON in answer"
    assert len(js.alerts()) == 1 and js.alerts()[0]["event_ids"] == ["a", "b"]


def test_overlapping_cameras_share_one_call_with_a_frame_each(monkeypatch):
    model = Model(real_unless_vest)
    v, _ = verifier(monkeypatch, model, groups={"hall": ["camA", "camB"]})
    js = FakeJS()
    asyncio.run(v.process(js, [start("camA", "person", 0.9, "a"), start("camB", "person", 0.95, "b"),
                               start("camC", "person", 0.5, "c")]))
    assert len(model.calls) == 2
    hall = next(c for c in model.calls if "camA" in c["text"])
    assert hall["images"] == 3 and "on camera camB (image 1)" in hall["text"]   # top score's camera first
    ver = js.verified()
    assert ver["a"]["group"] == "site1.hall" and ver["a"]["call_id"] == ver["b"]["call_id"] != ver["c"]["call_id"]


def test_more_boxes_than_fit_take_another_call_then_the_check_limit(monkeypatch):
    model = Model(lambda boxes: {"boxes": [{"id": n, "real": False, "label": "none"} for n, _ in boxes]})
    v, _ = verifier(monkeypatch, model, max_boxes=3, max_checks_per_group=2)
    js = FakeJS()
    asyncio.run(v.process(js, [start("camA", "person", 0.9 - i / 100, f"e{i}") for i in range(8)]))
    assert len(model.calls) == 2
    ver = js.verified()
    assert [ver[f"e{i}"]["status"] for i in range(8)] == ["verified"] * 6 + ["unverified"] * 2
    assert ver["e7"]["reason"] == "check limit" and ver["e0"]["real"] is False


def test_far_apart_box_is_drawn_dashed_and_cropped_from_its_own_snapshot(monkeypatch):
    model = Model(real_unless_vest)
    v, _ = verifier(monkeypatch, model)
    js = FakeJS()
    asyncio.run(v.process(js, [start("camA", "person", 0.9, "a", ts="2026-11-26T00:11:27.000+00:00"),
                               start("camA", "car", 0.5, "b", ts="2026-11-26T00:11:30.000+00:00")]))
    assert "2: car (score 0.50) on camera camA, 3.0 s from the frame (dashed)" in model.calls[0]["text"]


def test_known_regular_is_left_out_of_the_alert_and_noted(monkeypatch):
    def answer(boxes):
        return {"description": "Our car and a stranger's car.", "boxes": [
            {"id": 1, "real": True, "label": "vehicle", "subject": "My car"},
            {"id": 2, "real": True, "label": "vehicle", "detail": "red ute"}]}
    model = Model(answer)
    v, pushed = verifier(monkeypatch, model)
    v.subjects = [sl.add_ref(sl.clean({"site": "site1", "name": "My car", "kind": "vehicle", "ignore": True}), "e0",
                             jpeg(32, 32))]
    js = FakeJS()
    asyncio.run(v.process(js, [start("camA", "car", 0.9, "mine"), start("camA", "car", 0.8, "ute")]))
    assert "My car" in model.calls[0]["text"] and model.calls[0]["images"] == 3
    ver = js.verified()
    assert ver["mine"]["suppressed"] == {"by": "subject", "rule": "vehicles", "subject": "My car"}
    assert ver["ute"]["suppressed"] is None
    al = js.alerts()
    assert len(al) == 1 and al[0]["event_ids"] == ["ute"] and al[0]["ignored"] == ["My car"]
    assert al[0]["title"] == "cvkit site1: red ute on camA" and "Not alerted: My car (known)." in al[0]["text"]


def test_watch_rule_is_answered_per_box(monkeypatch):
    def answer(boxes):
        return {"boxes": [{"id": 1, "real": True, "label": "person", "matches": []},
                          {"id": 2, "real": True, "label": "vehicle", "detail": "white van", "matches": ["w1"]}]}
    model = Model(answer)
    v, pushed = verifier(monkeypatch, model, rules=[
        Rule.from_dict({"name": "Delivery", "labels": ["vehicle", "person"], "watch_for": "a delivery van"})])
    js = FakeJS()
    asyncio.run(v.process(js, [start("camA", "person", 0.9, "p"), start("camA", "truck", 0.8, "v")]))
    assert "w1: a delivery van" in model.calls[0]["text"]
    ver = js.verified()
    assert ver["v"]["verdict"]["matches"] == ["a delivery van"] and not ver["p"]["verdict"]["matches"]
    al = js.alerts()
    assert len(al) == 1 and al[0]["event_ids"] == ["v"] and al[0]["matched"] == "a delivery van"
    assert al[0]["title"] == "Delivery: white van, camA"


def test_others_outside_every_box_alert_once_through_include_others(monkeypatch):
    def answer(boxes):
        return {"others": {"animal": 2, "kinds": ["2 dogs"]}, "boxes": [
            {"id": n, "real": True, "label": "person"} for n, _ in boxes]}
    model = Model(answer)
    v, pushed = verifier(monkeypatch, model, rules=[Rule(name="dogs", labels=["animal"], include_others=True)])
    js = FakeJS()
    asyncio.run(v.process(js, [start("camA", "person", 0.9, "a"), start("camA", "person", 0.8, "b")]))
    al = js.alerts()
    assert len(al) == 1 and al[0]["event_ids"] == ["a"] and al[0]["label"] == "animal"
    assert "2 dogs" in al[0]["title"]
    assert js.verified()["b"]["verdict"]["others"] == {"animal": 2, "kinds": ["2 dogs"]}


def test_no_snapshot_budget_and_cloud_off_keep_their_old_paths(monkeypatch):
    model = Model(real_unless_vest)
    v, _ = verifier(monkeypatch, model)
    js = FakeJS(missing={"a"})
    asyncio.run(v.process(js, [start("camA", "person", 0.9, "a"), start("camB", "person", 0.9, "b")]))
    ver = js.verified()
    assert ver["a"]["status"] == "unverified" and ver["a"]["reason"] == "no snapshot" and ver["b"]["real"] is True
    v, _ = verifier(monkeypatch, model, max_usd_day=0.0)
    js = FakeJS()
    model.calls.clear()
    asyncio.run(v.process(js, [start("camA", "person", 0.9, "a")]))
    assert not model.calls and js.verified()["a"]["reason"] == "daily budget used"
    v, _ = verifier(monkeypatch, model)
    v.cloud = {"enabled": False, "sample_pct": 0.0}
    js = FakeJS()
    asyncio.run(v.process(js, [start("camA", "person", 0.9, "a"), start("camA", "car", 0.8, "b")]))
    assert not model.calls and {d["status"] for d in js.verified().values()} == {"hailo"}


def test_out_of_credit_goes_hailo_only(monkeypatch):
    def post(*a):
        return None, {}, 0.5, "HTTP 402: no credit"
    monkeypatch.setattr(vision, "_post", post)
    v = service.Verifier(service.Config(rules=[Rule(labels=["person"])]))
    v.key = "k"
    monkeypatch.setattr(alerts.Alerter, "push", lambda self, *a: [])
    js = FakeJS()
    asyncio.run(v.process(js, [start("camA", "person", 0.9, "a"), start("camA", "car", 0.8, "b")]))
    assert {d["status"] for d in js.verified().values()} == {"hailo"} and v._no_credit()


def test_body_extra():
    assert vision.body_extra() == {}
    assert vision.body_extra("off") == {"reasoning": {"enabled": False}}
    assert vision.body_extra("low", private=True) == {"reasoning": {"effort": "low"},
                                                      "provider": {"data_collection": "deny"}}


def test_multibox_model_and_reasoning_apply_to_multi_box_calls_only(monkeypatch):
    def only_first(boxes):
        return {"boxes": [{"id": 1, "real": True, "label": "person"}]}
    model = Model(only_first, single=lambda text: {"real": True, "label": "person"})
    v, _ = verifier(monkeypatch, model, multibox_model="cheap/vision", multibox_reasoning="off")
    v.model = "main/model"
    js = FakeJS()
    asyncio.run(v.process(js, [start("camA", "person", 0.9, "a"), start("camA", "person", 0.5, "b")]))
    multi, single = model.calls
    assert multi["model"] == "cheap/vision" and multi["extra"] == {"reasoning": {"enabled": False},
                                                                   "provider": {"data_collection": "deny"}}
    assert single["model"] == "main/model" and single["extra"] == {}     # the skipped box's one-box check
    assert js.verified()["a"]["model"] == "cheap/vision"


def test_multibox_model_defaults_to_the_main_model_and_falls_back(monkeypatch):
    model = Model(real_unless_vest, fail_models={"cheap/vision"})
    v, _ = verifier(monkeypatch, model, multibox_model="cheap/vision", multibox_reasoning="off",
                    fallback="safe/model", private_providers=False)
    js = FakeJS()
    asyncio.run(v.process(js, [start("camA", "person", 0.9, "a")]))
    assert [(c["model"], c["extra"]) for c in model.calls] == [("cheap/vision", {"reasoning": {"enabled": False}}),
                                                                ("safe/model", {})]
    ver = js.verified()["a"]
    assert ver["model"] == "safe/model" and ver["fallback_from"] == "cheap/vision"
    model = Model(real_unless_vest)
    v, _ = verifier(monkeypatch, model)
    v.model = "kv/pick"
    asyncio.run(v.process(FakeJS(), [start("camA", "person", 0.9, "a")]))
    assert model.calls[0]["model"] == "kv/pick"
