"""Rules with plain-word conditions and known subjects; the rule tools (plain English and MCP); the subject store."""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import io
import json

import pytest
from PIL import Image

from cvkit_verify import ruletools, subjects as sl, vision
from cvkit_verify.alerts import Alerter, Rule, parse_rules

NOW = dt.datetime(2026, 12, 9, 22, 0)


def jpeg(w=320, h=180, rgb=(80, 80, 80)) -> bytes:
    b = io.BytesIO()
    Image.new("RGB", (w, h), rgb).save(b, "JPEG")
    return b.getvalue()


# -- rules ----------------------------------------------------------------------------------------------------
def test_rule_needs_the_model_for_watch_for_and_subjects():
    r = Rule.from_dict({"name": "possum", "labels": ["animal"], "watch_for": "  a   possum ", "unverified": True})
    assert r.watch_for == "a possum" and r.needs_model
    assert not r.matches("deck", "animal", 0.9, verified=True, now=NOW)                       # model didn't say yes
    assert r.matches("deck", "animal", 0.9, verified=True, now=NOW, answers={"possum": True})
    assert not r.matches("deck", "animal", 0.9, verified=True, now=NOW, answers={"possum": True}, checked=False)  # Hailo only
    assert not r.matches("deck", "animal", 0.0, verified=False, now=NOW, answers={"possum": True})               # unverified


def test_rule_subjects_and_unknown_only():
    ours = Rule.from_dict({"name": "bella", "labels": ["animal"], "subjects": ["Bella"]})
    strangers = Rule.from_dict({"name": "intruder dog", "labels": ["animal"], "unknown_only": True})
    assert ours.matches("yard", "animal", 0.8, True, NOW, subject="bella")
    assert not ours.matches("yard", "animal", 0.8, True, NOW, subject=None)
    assert strangers.matches("yard", "animal", 0.8, True, NOW, subject=None)
    assert not strangers.matches("yard", "animal", 0.8, True, NOW, subject="Bella")
    with pytest.raises(ValueError):
        Rule.from_dict({"name": "x", "labels": ["animal"], "subjects": ["Bella"], "unknown_only": True})


def test_plain_rules_still_work_and_round_trip():
    rules = parse_rules(json.dumps([{"name": "person", "labels": ["person"]}]))
    assert rules[0].to_dict()["watch_for"] == "" and not rules[0].needs_model
    a = Alerter(rules)
    assert a.due("gate", "g", "person", 0.9, True).name == "person"


# -- vision prompt and answers --------------------------------------------------------------------------------
def test_questions_and_subjects_go_into_one_call_and_come_back():
    claim = vision.Claim("dog", 0.7, [0.1, 0.1, 0.5, 0.6], "yard", questions={"intruder dog": "a dog that isn't ours"},
                         subjects=[{"name": "Bella", "description": "black labrador", "refs": [jpeg(), jpeg()]}])
    m = vision.messages(jpeg(), claim)
    content = m[1]["content"]
    assert len([x for x in content if x["type"] == "image_url"]) == 4         # frame, crop, two pictures of Bella
    text = content[0]["text"]
    assert "- w1: a dog that isn't ours" in text and '"Bella" (black labrador): images 3, 4' in text
    v = vision.parse("m", '{"real": true, "label": "animal", "confidence": 0.9, "description": "a dog",'
                          ' "detail": "labrador", "matches": [], "subject": "bella"}', claim)
    assert v.answers == {"intruder dog": False} and v.subject == "Bella" and v.detail == "labrador"
    v2 = vision.parse("m", '{"real": true, "label": "animal", "subject": "Rex"}', claim)
    assert v2.subject is None                                                    # only names it was given


def test_plain_claim_prompt_is_unchanged():
    m = vision.messages(jpeg(), vision.Claim("person", 0.6, [0.1, 0.1, 0.3, 0.5], "gate"))
    assert len(m[1]["content"]) == 3 and "checks" not in m[1]["content"][0]["text"]


# -- rule tools -----------------------------------------------------------------------------------------------
def test_tools_add_update_remove_with_validation():
    rules = []
    rules, out = ruletools.apply(rules, "add_rule", {"name": "raven", "labels": ["animal"], "watch_for": "a forest raven"})
    assert out == "added rule 'raven'" and rules[0]["watch_for"] == "a forest raven"
    with pytest.raises(ruletools.ToolError):
        ruletools.apply(rules, "add_rule", {"name": "Raven", "labels": ["animal"]})        # duplicate name
    with pytest.raises(ruletools.ToolError):
        ruletools.apply(rules, "add_rule", {"name": "x", "labels": ["possum"]})           # not a family
    rules, _ = ruletools.apply(rules, "update_rule", {"name": "raven", "changes": {"hours": "05:00-09:00"}})
    assert rules[0]["hours"] == "05:00-09:00"
    rules, _ = ruletools.apply(rules, "remove_rule", {"name": "RAVEN"})
    assert rules == []


class FakeResp:
    def __init__(self, j):
        self.status_code, self._j = 200, j

    def json(self):
        return self._j


class FakeSession:
    """Answers like a tool-calling model: list_rules, then add_rule, then a reply."""
    def __init__(self):
        self.turn, self.bodies = 0, []

    def post(self, url, json=None, **k):
        self.bodies.append(json)
        self.turn += 1
        call = lambda name, args: {"id": f"c{self.turn}", "type": "function",
                                   "function": {"name": name, "arguments": __import__("json").dumps(args)}}
        if self.turn == 1:
            msg = {"content": "", "tool_calls": [call("list_rules", {})]}
        elif self.turn == 2:
            msg = {"content": "", "tool_calls": [call("add_rule", {"name": "possum on the deck", "labels": ["animal"],
                                                                   "cameras": ["deck"], "watch_for": "a possum",
                                                                   "hours": "19:00-06:30"})]}
        else:
            msg = {"content": "Added a rule for possums on the deck at night."}
        return FakeResp({"choices": [{"message": msg}], "usage": {"cost": 0.0002}})


def test_draft_runs_tool_calls_on_a_copy():
    start = [{"name": "person", "labels": ["person"], "cameras": ["*"]}]
    s = FakeSession()
    res = ruletools.draft("k", "m", "possums on the deck at night please", start, {"cameras": []}, session=s)
    assert [r["name"] for r in res["rules"]] == ["person", "possum on the deck"]
    assert res["changes"] == ["added rule 'possum on the deck'"] and res["cost"] == pytest.approx(0.0006)
    assert start == [{"name": "person", "labels": ["person"], "cameras": ["*"]}]          # caller's list untouched
    assert s.bodies[0]["tools"][0]["function"]["name"] == "list_rules"


def test_mcp_lists_tools_and_saves_writes():
    store = {"rules": [], "rev": 3}

    async def load():
        return store["rules"], store["rev"]

    async def save(rules, rev):
        assert rev == store["rev"]
        store["rules"], store["rev"] = rules, rev + 1
        return store["rev"]

    run = lambda b: asyncio.run(ruletools.mcp(b, load, save, {}))
    init = run({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    assert init["result"]["capabilities"]["tools"] is not None
    assert run({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    names = [t["name"] for t in run({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]]
    assert {"add_rule", "update_rule", "remove_rule", "list_rules"} <= set(names)
    r = run({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "add_rule", "arguments": {"name": "raven", "labels": ["animal"], "watch_for": "a forest raven"}}})
    assert "saved" in r["result"]["content"][0]["text"] and store["rules"][0]["name"] == "raven" and store["rev"] == 4
    bad = run({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "remove_rule", "arguments": {"name": "nope"}}})
    assert bad["result"]["isError"]
    assert run({"jsonrpc": "2.0", "id": 5, "method": "bogus"})["error"]["code"] == -32601


# -- subjects -------------------------------------------------------------------------------------------------
def test_subject_store_rules():
    with pytest.raises(ValueError):
        sl.clean({"site": "home", "name": " ", "kind": "animal"})
    with pytest.raises(ValueError):
        sl.clean({"site": "home", "name": "Bella", "kind": "dragon"})
    doc = sl.clean({"site": "home", "name": "Bella", "kind": "animal", "description": "black lab"})
    crop = sl.ref_crop(jpeg(640, 360), [0.2, 0.2, 0.6, 0.9])
    assert max(Image.open(io.BytesIO(crop)).size) <= sl.REF_PX
    for i in range(6):
        doc = sl.add_ref(doc, f"e{i}", crop)
    assert [r["event_id"] for r in doc["refs"]] == ["e2", "e3", "e4", "e5"]              # newest MAX_REFS kept
    assert "jpeg_b64" not in json.dumps(sl.public(doc))
    other = sl.clean({"site": "home", "name": "Sam", "kind": "person"})
    assert [s["name"] for s in sl.for_check([doc, other], "home", "animal")] == ["Bella"]  # same kind, with a picture
    assert sl.key("home", "Bella the Lab!") == "home.bella-the-lab"


def test_service_asks_rule_questions_and_sends_subject_pictures():
    from cvkit_verify.service import Config, Verifier
    v = Verifier(Config(rules=[Rule.from_dict({"name": "intruder dog", "labels": ["animal"], "cameras": ["yard*"],
                                                "unknown_only": True, "watch_for": "a dog"}),
                               Rule.from_dict({"name": "person", "labels": ["person"]})]))
    doc = sl.add_ref(sl.clean({"site": "home", "name": "Bella", "kind": "animal"}), "e1", jpeg(64, 64))
    v.subjects = [doc]
    q, subs = v.extras({"label": "dog", "camera": "yard-east", "site": "home"})
    assert q == {"intruder dog": "a dog"} and subs[0]["name"] == "Bella" and subs[0]["refs"][0][:2] == b"\xff\xd8"
    q2, subs2 = v.extras({"label": "person", "camera": "yard-east", "site": "home"})
    assert q2 == {} and subs2 == []
    v.cfg.identify = "off"
    assert v.extras({"label": "dog", "camera": "yard-east", "site": "home"})[1] == []


# -- watch phrases: alert on what's described, once per arrival -------------------------------------------------
DELIVERY = "a delivery van, courier, or someone dropping off a parcel"


def test_watch_phrases_are_compact_deduped_and_answered_by_id():
    claim = vision.Claim("truck", 0.7, [0.5, 0.3, 0.6, 0.5], "tapo-parking",
                         questions={"Delivery": DELIVERY, "Delivery (night)": DELIVERY, "Raven": " a  forest raven"})
    text = vision.messages(jpeg(), claim)[1]["content"][0]["text"]
    assert text.count(DELIVERY) == 1 and f"- w1: {DELIVERY}" in text and "- w2: a forest raven" in text
    assert '"matches": ["w1", ...]' in text and "w3" not in text
    extra = vision.extras(claim)[0]
    assert len(extra) < 450                                                   # rides on every call: keep it short
    v = vision.parse("m", '{"real": true, "label": "vehicle", "detail": "white van with green markings", "matches": ["w1"]}', claim)
    assert v.matches == [DELIVERY] and v.answers == {"Delivery": True, "Delivery (night)": True, "Raven": False}
    # a model that answers with the phrase itself, or a bare string, still counts; unknown ids don't
    v2 = vision.parse("m", '{"real": true, "label": "animal", "matches": "A forest raven"}', claim)
    assert v2.matches == ["a forest raven"] and v2.answers["Raven"] and not v2.answers["Delivery"]
    assert vision.parse("m", '{"real": true, "label": "vehicle", "matches": ["w9"]}', claim).matches == []


def test_watch_rule_alerts_on_arrival_not_while_parked(monkeypatch):
    from cvkit_verify import alerts
    clock = [1000.0]
    monkeypatch.setattr(alerts.time, "time", lambda: clock[0])
    rule = Rule.from_dict({"name": "Delivery", "labels": ["vehicle", "person"], "watch_for": DELIVERY, "cooldown_s": 0})
    assert rule.rearm_s == 1800
    a = Alerter([rule])
    yes = {"Delivery": True}
    go = lambda cam="tapo-parking": a.decide(cam, f"home.{cam}", "vehicle", 0.9, True, yes, site="home")
    assert go()[0] is rule                                                   # the van arrives
    for _ in range(5):                                                       # parked: the gate keeps firing
        clock[0] += 600
        r, why = go()
        assert r is None and why["by"] == "seen" and why["rule"] == "Delivery" and why["since_s"] == 600
    assert go("tapo-drive")[0] is rule                                       # another camera: its own arrival
    clock[0] += 1801                                                         # gone for longer than rearm_s
    assert go()[0] is rule                                                   # the next delivery alerts
    assert a.decide("tapo-parking", "home.tapo-parking", "vehicle", 0.9, True, {"Delivery": False}, site="home") == (None, None)


def test_dont_alert_subjects_are_skipped_unless_a_rule_names_them():
    anyone = Rule.from_dict({"name": "vehicle", "labels": ["vehicle"], "cooldown_s": 0})
    a = Alerter([anyone])
    r, why = a.decide("tapo-parking", "g", "vehicle", 0.9, True, subject="My car", site="home", ignored={"my car"})
    assert r is None and why == {"by": "subject", "rule": "vehicle", "subject": "My car"}
    assert a.decide("tapo-parking", "g", "vehicle", 0.9, True, subject="Visitor", site="home", ignored={"my car"})[0] is anyone
    assert a.decide("tapo-parking", "g", "vehicle", 0.9, True, subject=None, site="home", ignored={"my car"})[0] is anyone
    named = Rule.from_dict({"name": "my car is home", "labels": ["vehicle"], "subjects": ["My car"], "cooldown_s": 0})
    assert Alerter([named]).decide("p", "g", "vehicle", 0.9, True, subject="My car", ignored={"my car"})[0] is named
    assert Alerter([anyone]).due("p", "g", "vehicle", 0.0, False) is anyone   # Hailo-only/unverified: nothing to match on


def test_subject_ignore_flag_drawn_box_and_check_order():
    doc = sl.clean({"site": "home", "name": "My car", "kind": "vehicle", "ignore": True})
    assert doc["ignore"] is True and sl.clean({"site": "home", "name": "x", "ignore": "yes"})["ignore"] is False
    assert sl.clean_bbox([0.6, 0.7, 0.2, 0.1]) == [0.2, 0.1, 0.6, 0.7] and sl.clean_bbox([-1, 0, 2, 0.5]) == [0.0, 0.0, 1.0, 0.5]
    for bad in ([0.1, 0.1, 0.105, 0.5], [0, 0, 1], "x", [0, 0, "a", 1]):
        with pytest.raises(ValueError):
            sl.clean_bbox(bad)
    crop = sl.ref_crop(jpeg(1920, 1080), [0.5, 0.5, 0.6, 0.6], px=4096, margin=0.04)   # from the full-size snapshot
    assert Image.open(io.BytesIO(crop)).size == (207, 117)
    tagged_later = sl.add_ref(sl.clean({"site": "home", "name": "Visitor", "kind": "vehicle"}), "e2", jpeg(32, 32))
    tagged_later["refs"][-1]["at"] = "2099-01-01T00:00:00+00:00"
    mine = sl.add_ref(doc, "e1", jpeg(32, 32))
    assert [s["name"] for s in sl.for_check([tagged_later, mine], "home", "vehicle")] == ["My car", "Visitor"]
    assert sl.ignored([mine, tagged_later], "home") == {"my car"} and sl.ignored([mine], "away") == set()


def test_only_phrases_of_rules_that_could_fire_ride_on_the_call():
    from cvkit_verify.service import Config, Verifier
    v = Verifier(Config(tz="UTC", rules=[
        Rule.from_dict({"name": "Delivery", "labels": ["vehicle", "person"], "cameras": ["tapo-parking"], "watch_for": DELIVERY}),
        Rule.from_dict({"name": "Raven", "labels": ["animal"], "watch_for": "a forest raven"}),
        Rule.from_dict({"name": "off", "labels": ["vehicle"], "watch_for": "a tractor", "enabled": False}),
        Rule.from_dict({"name": "never now", "labels": ["vehicle"], "watch_for": "a fire truck",
                        "hours": (lambda t: f"{t:%H}:00-{t:%H}:00")(dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=2))})]))
    assert v.extras({"label": "truck", "camera": "tapo-parking", "site": "home"})[0] == {"Delivery": DELIVERY}
    assert v.extras({"label": "truck", "camera": "back-deck", "site": "home"})[0] == {}
    assert v.extras({"label": "person", "camera": "tapo-parking", "site": "home"})[0] == {"Delivery": DELIVERY}


class _JS:
    def __init__(self):
        self.published = []

    async def get_last_msg(self, stream, subject, direct=False):
        return type("M", (), {"data": jpeg()})()

    async def publish(self, subject, data, headers=None):
        self.published.append((subject, json.loads(data)))


def _start(eid, label="truck", cam="tapo-parking"):
    return {"kind": "start", "site": "home", "camera": cam, "label": label, "max_confidence": 0.7,
            "bbox": [0.5, 0.3, 0.6, 0.5], "event_id": eid, "ts": "2026-12-09T01:00:00+00:00",
            "snapshot": {"subject": f"snapshots.home.{cam}.{eid}"}}


def test_service_delivery_alert_once_and_known_regular_not_alerted(monkeypatch):
    from cvkit_verify import alerts, service
    v = service.Verifier(service.Config(multi_box=False, rules=[
        Rule.from_dict({"name": "Delivery", "labels": ["vehicle", "person"], "watch_for": DELIVERY, "cooldown_s": 0}),
        Rule.from_dict({"name": "vehicle", "labels": ["vehicle"], "cooldown_s": 0})]))
    v.key, v.names = "k", {"home.tapo-parking": "Parking"}
    v.subjects = [sl.add_ref(sl.clean({"site": "home", "name": "My car", "kind": "vehicle", "ignore": True}), "e0", jpeg(32, 32))]
    answer = {}

    def fake_verify(key, model, jpg, claim, **kw):
        answer["claim"] = claim
        return vision.parse(model, json.dumps(answer["json"]), claim)
    monkeypatch.setattr(vision, "verify", fake_verify)
    titles = []
    monkeypatch.setattr(alerts.Alerter, "push", lambda self, title, *a: titles.append(title) or [])
    js = _JS()
    answer["json"] = {"real": True, "label": "vehicle", "confidence": 0.9, "detail": "white van with green markings",
                      "description": "A white van with green markings is parked in the lot.", "matches": ["w1"], "subject": None}
    asyncio.run(v.process(js, [_start("e1")]))
    assert answer["claim"].questions == {"Delivery": DELIVERY} and answer["claim"].subjects[0]["name"] == "My car"
    assert titles == ["Delivery: white van with green markings, Parking"]
    al = [d for s, d in js.published if s.startswith("alerts.")][-1]
    assert al["rule"] == "Delivery" and al["matched"] == DELIVERY and al["verdict"]["matches"] == [DELIVERY]
    # the same van, still parked, fires the gate again: no second delivery alert (the plain vehicle rule may)
    asyncio.run(v.process(js, [_start("e2")]))
    assert [d["rule"] for s, d in js.published if s.startswith("alerts.")] == ["Delivery", "vehicle"]
    v.alerter.rules = v.alerter.rules[:1]                                    # with only the delivery rule: silence
    asyncio.run(v.process(js, [_start("e2b")]))
    ev = [d for s, d in js.published if s.startswith("events.verified.") and d["event_id"] == "e2b"][0]
    assert ev["suppressed"]["by"] == "seen" and ev["suppressed"]["rule"] == "Delivery" and len(titles) == 2
    v.alerter.rules.append(Rule.from_dict({"name": "vehicle", "labels": ["vehicle"], "cooldown_s": 0}))
    # my own car: recognised as a don't-alert subject, so nothing alerts, and the event says why
    answer["json"] = {"real": True, "label": "vehicle", "confidence": 0.9, "detail": "teal sedan", "matches": [],
                      "description": "A teal sedan parked.", "subject": "my car"}
    asyncio.run(v.process(js, [_start("e3", "car")]))
    ev = [d for s, d in js.published if s.startswith("events.verified.") and d["event_id"] == "e3"][0]
    assert ev["suppressed"] == {"by": "subject", "rule": "vehicle", "subject": "My car"} and len(titles) == 2
    assert ev["verdict"]["subject"] == "My car" and v.stats["suppressed"] == 2


def test_rule_tools_take_rearm_and_explain_deliveries():
    rules, _ = ruletools.apply([], "add_rule", {"name": "Delivery", "labels": ["vehicle", "person"],
                                                "watch_for": DELIVERY, "rearm_s": 3600})
    assert rules[0]["rearm_s"] == 3600 and rules[0]["watch_for"] == DELIVERY
    assert "rearm_s" in ruletools.TOOLS[3]["inputSchema"]["properties"] and "delivery arrives" in ruletools.SYSTEM
    with pytest.raises(ruletools.ToolError):
        ruletools.apply([], "add_rule", {"name": "x", "labels": ["vehicle"], "rearm_s": "soon"})
