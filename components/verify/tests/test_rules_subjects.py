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
    assert "q1: is it a dog that isn't ours?" in text and '"Bella" (black labrador): images 3, 4' in text
    v = vision.parse("m", '{"real": true, "label": "animal", "confidence": 0.9, "description": "a dog",'
                          ' "detail": "labrador", "checks": {"q1": false}, "subject": "bella"}', claim)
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
