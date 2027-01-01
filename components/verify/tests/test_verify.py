import asyncio
import datetime as dt
import io
import json
import os

import pytest

from PIL import Image

from cvkit_verify import alerts, service, vision
from evals import run


def jpeg(w=960, h=720):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (120, 120, 120)).save(buf, "JPEG")
    return buf.getvalue()


def test_parse_variants():
    v = vision.parse("m", 'Sure: {"real": true, "label": "Truck", "people": 2, "confidence": 0.9, "description": "x"}')
    assert v.ok and v.real and v.label == "vehicle" and v.people == 2
    v = vision.parse("m", '```json\n{"real": "false", "label": "ladder"}\n```')
    assert v.ok and not v.real and v.label == "none"
    assert not vision.parse("m", "I cannot tell").ok
    assert not vision.parse("m", '{"real": true, "people": "lots"}').ok


def test_parse_others():
    v = vision.parse("m", '{"real": true, "label": "person", "people": 1, "confidence": 0.9, '
                          '"others": {"animal": 2, "vehicle": 0, "bicycle": 0, "person": 0, "kinds": ["2 dogs"]}, '
                          '"description": "A person in blue stands by the fence with two dogs"}')
    assert v.ok and v.real and v.label == "person" and v.others == {"animal": 2, "kinds": ["2 dogs"]}
    assert vision.others_text(v.others) == "2 dogs"
    # older answers without "others" still parse, with nothing else in view
    v = vision.parse("m", '{"real": true, "label": "person", "people": 1, "confidence": 0.9, "description": "x"}')
    assert v.ok and v.others == {} and vision.others_text(v.others) == ""
    # junk never fails the verdict: bad shapes, bad counts, unknown families, plurals, COCO names
    for raw in ('"others": "two dogs"', '"others": [1, 2]', '"others": null', '"others": {"animal": "lots"}',
                '"others": {"tree": 3, "animal": true, "vehicle": -1}'):
        v = vision.parse("m", '{"real": false, "label": "none", %s}' % raw)
        assert v.ok and not v.real and v.others == {}, raw
    v = vision.parse("m", '{"real": true, "label": "car", "others": {"dogs": 1, "Cats": "2", "trucks": 1, '
                          '"bus": 1, "people": 3, "kinds": "a cat"}}')
    assert v.others == {"animal": 3, "vehicle": 2, "person": 3, "kinds": ["a cat"]}
    assert vision.others_text({"animal": 2, "vehicle": 1}) == "2 animals, 1 vehicle"
    assert '"others"' in vision.SYSTEM and "FULL frame" in vision.SYSTEM


def test_crop_square_and_clamped():
    c = Image.open(io.BytesIO(vision.crop(jpeg(), [0.97, 0.0, 1.0, 0.05])))
    assert c.size == (448, 448)


def test_messages_have_two_images():
    m = vision.messages(jpeg(), vision.Claim("person", 0.6, [0.1, 0.1, 0.2, 0.3], "cam"))
    assert [p["type"] for p in m[1]["content"]] == ["text", "image_url", "image_url"]


def test_score_and_pick():
    case = {"truth": {"real": True, "labels": ["person"], "people": 1}}
    good = vision.Verdict("a", True, real=True, label="person", people=1)
    assert run.score(case, good)["quality"] == 10.0
    assert run.score(case, vision.Verdict("a", False))["quality"] == 0
    assert run.score(case, vision.Verdict("a", True, real=False, label="none"))["quality"] == 0.0
    rows = [
        {"model": "big", "quality": 9.8, "recall": 1.0, "p50_s": 4, "valid": 1, "cost": 0.004},
        {"model": "cheap", "quality": 9.6, "recall": 0.96, "p50_s": 3, "valid": 1, "cost": 0.0003},
        {"model": "cheaper-misses", "quality": 9.6, "recall": 0.9, "p50_s": 2, "valid": 1, "cost": 0.0001},
        {"model": "slow", "quality": 9.7, "recall": 1.0, "p50_s": 30, "valid": 1, "cost": 0.0002},
    ]
    p = run.pick(rows)
    assert p["best"] == "big" and p["value"] == "cheap" and p["fast"] == "cheap"


def test_rule_hours_wrap_midnight():
    r = alerts.Rule(hours="18:00-06:30")
    assert r.in_hours(dt.datetime(2026, 1, 1, 23, 0)) and r.in_hours(dt.datetime(2026, 1, 1, 5, 0))
    assert not r.in_hours(dt.datetime(2026, 1, 1, 12, 0))


def test_cooldown_per_group():
    a = alerts.Alerter([alerts.Rule(labels=["person"], cooldown_s=300)])
    assert a.due("axis-81-2", "site1.hall", "person", 0.9, True)
    assert not a.due("axis-81-3", "site1.hall", "person", 0.9, True)  # same group: cooled down
    assert a.due("axis-82-1", "site1.axis-82-1", "person", 0.9, True)
    assert not a.due("axis-82-2", "site1.axis-82-2", "vehicle", 0.9, True)  # no rule for vehicles


class FakeMsg:
    def __init__(self, data):
        self.data = data


class FakeJS:
    def __init__(self):
        self.published = []

    async def get_last_msg(self, stream, subject, direct=False):
        return FakeMsg(jpeg())

    async def publish(self, subject, data, headers=None):
        self.published.append((subject, json.loads(data)))


def start(cam, label, conf, eid):
    return {"kind": "start", "site": "site1", "camera": cam, "label": label, "max_confidence": conf,
            "bbox": [0.1, 0.1, 0.2, 0.3], "event_id": eid, "ts": "2026-11-26T00:11:27.182+00:00",
            "snapshot": {"subject": f"snapshots.site1.{cam}.{eid}"}}


def test_dedupe_one_call_per_group_and_alert(monkeypatch):
    cfg = service.Config(multi_box=False, groups={"hall": ["axis-81-2", "axis-81-3", "axis-81-12"]},
                         rules=[alerts.Rule(labels=["person"])])
    v = service.Verifier(cfg)
    v.key = "k"
    calls = []

    def fake_verify(key, model, jpg, claim, **kw):
        calls.append(claim)
        return vision.Verdict(model, True, real=claim.label == "person", label="person" if claim.label == "person" else "none",
                              people=1, confidence=0.9, description="a worker walks", cost=0.0003, seconds=1.0)

    monkeypatch.setattr(vision, "verify", fake_verify)
    monkeypatch.setattr(alerts.Alerter, "push", lambda self, *a: [])
    js = FakeJS()
    batch = [start("axis-81-2", "person", 0.6, "e1"), start("axis-81-3", "person", 0.8, "e2"),
             start("axis-81-12", "person", 0.7, "e3"), start("axis-82-2", "dog", 0.5, "e4")]
    asyncio.run(v.process(js, batch))
    assert len(calls) == 2                                  # hall persons share one call
    assert max(c.confidence for c in calls if c.label == "person") == 0.8
    verified = [d for s, d in js.published if s.startswith("events.verified.")]
    assert len(verified) == 4
    assert {d["dedupe_of"] for d in verified if d["camera"] in ("axis-81-2", "axis-81-12")} == {"e2"}
    assert next(d for d in verified if d["event_id"] == "e4")["real"] is False
    alerts_ = [d for s, d in js.published if s.startswith("alerts.")]
    assert len(alerts_) == 1 and alerts_[0]["cameras"] == ["axis-81-12", "axis-81-2", "axis-81-3"]


def test_verified_event_carries_others_and_rule_can_match_on_them(monkeypatch):
    cfg = service.Config(multi_box=False, rules=[alerts.Rule(name="dogs", labels=["animal"], include_others=True),
                                alerts.Rule(name="vehicles", labels=["vehicle"])])
    v = service.Verifier(cfg)
    v.key = "k"
    others = {"animal": 2, "vehicle": 1, "kinds": ["2 dogs", "1 parked car"]}
    monkeypatch.setattr(vision, "verify", lambda key, model, jpg, claim, **kw: vision.Verdict(
        model, True, real=True, label="person", people=1, others=others, confidence=0.9,
        description="A person stands by the fence with two dogs"))
    pushed = []
    monkeypatch.setattr(alerts.Alerter, "push", lambda self, title, text, jpg, doc: pushed.append(title) or [])
    js = FakeJS()
    asyncio.run(v.process(js, [start("cam1", "person", 0.7, "e1")]))
    ver = [d for s, d in js.published if s.startswith("events.verified.")][0]
    assert ver["verdict"]["others"] == others and ver["verdict"]["label"] == "person" and ver["real"] is True
    al = [d for s, d in js.published if s.startswith("alerts.")]
    # the animal rule opted in; the vehicle rule didn't, so a parked car never alerts on its own
    assert len(al) == 1 and al[0]["rule"] == "dogs" and al[0]["label"] == "animal"
    assert al[0]["verdict"]["others"]["animal"] == 2 and "animal" in pushed[0]


def test_include_others_rule_matching():
    noon = dt.datetime(2026, 1, 1, 12, 0)
    plain, opt = alerts.Rule(labels=["animal"]), alerts.Rule(labels=["animal"], include_others=True)
    assert not plain.matches("cam", "person", 0.9, True, noon, others={"animal": 2})       # default unchanged
    assert opt.matches("cam", "person", 0.9, True, noon, others={"animal": 2})
    assert not opt.matches("cam", "person", 0.9, True, noon, others={"vehicle": 1})
    assert not opt.matches("cam", "person", 0.9, True, noon, others=None)
    assert not opt.matches("cam", "person", 0.9, False, noon, others={"animal": 2})        # unverified: no verdict
    assert alerts.parse_rules(json.dumps([{"name": "a", "labels": ["animal"], "include_others": 1}]))[0].include_others
    assert alerts.parse_rules(json.dumps([{"name": "a", "labels": ["animal"]}]))[0].include_others is False


def test_over_budget_publishes_unverified_and_still_alerts(monkeypatch):
    cfg = service.Config(multi_box=False, max_usd_day=0.0, rules=[alerts.Rule(labels=["person"])])
    v = service.Verifier(cfg)
    v.key = "k"
    monkeypatch.setattr(vision, "verify", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no call")))
    monkeypatch.setattr(alerts.Alerter, "push", lambda self, *a: [])
    js = FakeJS()
    asyncio.run(v.process(js, [start("axis-81-2", "person", 0.6, "e1")]))
    ver = [d for s, d in js.published if s.startswith("events.verified.")][0]
    assert ver["status"] == "unverified" and ver["reason"] == "daily budget used" and ver["real"] is None
    al = [d for s, d in js.published if s.startswith("alerts.")]
    assert al and al[0]["status"] == "unverified"


def test_rejected_rep_does_not_hide_a_real_event(monkeypatch):
    v = service.Verifier(service.Config(multi_box=False, rules=[alerts.Rule(labels=["person"])]))
    v.key = "k"
    seen = []

    def fake_verify(key, model, jpg, claim, **kw):
        seen.append(claim.confidence)
        real = claim.confidence < 0.6          # the 0.64 box is a vest; the 0.55 one is a person
        return vision.Verdict(model, True, real=real, label="person" if real else "none", confidence=0.9,
                              description="x", cost=0.0002)

    monkeypatch.setattr(vision, "verify", fake_verify)
    monkeypatch.setattr(alerts.Alerter, "push", lambda self, *a: [])
    js = FakeJS()
    asyncio.run(v.process(js, [start("axis-82-2", "person", 0.64, "vest"), start("axis-82-2", "person", 0.55, "man")]))
    assert seen == [0.64, 0.55]
    ver = {d["event_id"]: d for s, d in js.published if s.startswith("events.verified.")}
    assert ver["vest"]["real"] is False and ver["man"]["real"] is True and ver["man"]["dedupe_of"] is None
    assert any(s.startswith("alerts.") for s, _ in js.published)


def test_check_limit_marks_rest_unverified(monkeypatch):
    v = service.Verifier(service.Config(multi_box=False, max_checks_per_group=2, rules=[alerts.Rule(labels=["person"])]))
    v.key = "k"
    monkeypatch.setattr(vision, "verify", lambda *a, **k: vision.Verdict("m", True, real=False, label="none"))
    monkeypatch.setattr(alerts.Alerter, "push", lambda self, *a: [])
    js = FakeJS()
    asyncio.run(v.process(js, [start("c", "person", 0.9 - i / 10, f"e{i}") for i in range(4)]))
    ver = {d["event_id"]: d for s, d in js.published if s.startswith("events.verified.")}
    assert [ver[f"e{i}"]["status"] for i in range(4)] == ["verified", "verified", "unverified", "unverified"]
    assert ver["e3"]["reason"] == "check limit" and ver["e3"]["dedupe_of"] == "e2"


def test_run_keeps_answer_fields(monkeypatch):
    monkeypatch.setattr(vision, "verify", lambda *a, **k: vision.Verdict("m", True, real=True, label="vehicle", people=3))
    case = {"id": "c", "jpeg": b"", "camera": "x", "claim": {"label": "car", "confidence": 0.5, "bbox": [0, 0, 1, 1]},
            "truth": {"real": True, "labels": ["vehicle"], "people": 0}}
    r = run.run("k", ["m"], [case], log=lambda *a: None)[0]
    assert r["answer_label"] == "vehicle" and r["answer_people"] == 3 and r["label"] == 1 and r["people"] == 0



def test_public_report_hides_site(tmp_path):
    from evals import publish, report
    rows = [{"model": "a/m", "quality": 9.8, "accuracy": 0.99, "recall": 1.0, "rejection": 0.96, "label": 0.9,
             "people": 0.8, "valid": 1.0, "cost": 0.0001, "p50_s": 4.0, "p90_s": 6.0}]
    case = {"id": "real-01", "camera": "axis-81-2", "jpeg": jpeg(), "claim": {"label": "person", "confidence": 0.6,
            "bbox": [0.1, 0.1, 0.2, 0.3]}, "truth": {"real": True, "labels": ["person"], "people": 1}}
    res = {"model": "a/m", "case": "real-01", "truth": case["truth"], "ok": True, "real": True, "answer_label": "person",
           "answer_people": 1, "confidence": 0.9, "description": "a worker walks past", "cost": 0.0001,
           "seconds": 2.0, "verdict": 1, "label": 1, "people": 1, "quality": 10.0}
    rec = {"stamp": "2026-12-01-0630", "n_cases": 1, "n_real": 1, "spent": 2.4, "repeats": 1, "summary": rows,
           "results": [res], "pick": {"best": "a/m", "value": "a/m", "fast": "a/m", "rule": run.pick(rows)["rule"]}}
    priv = publish.page(rec, [{"stamp": "x", "value": "a/m", "best": "a/m", "n_models": 1, "spent": 1}])
    assert "site cameras" in priv and "Runs" in priv
    d = report.write(rec, [case], tmp_path)
    assert d.name == "2026-12-01" and (d / "cases" / "real-01-crop.jpg").exists()
    for page in ("index.html", "method.html"):
        text = (d / page).read_text()
        for word in ("axis-81", "NATS", "tank row", "tree/main"):
            assert word not in text, (page, word)
    method = (d / "method.html").read_text()
    assert "a worker walks past" in method and "camera A" in method and 'src="cases/real-01.jpg"' in method
    assert "method.html" in (d / "index.html").read_text()
    m = json.loads((tmp_path / "manifest.json").read_text())
    assert m["runs"][0]["path"] == "2026-12-01/" and "a/m" in m["runs"][0]["headline"]


def test_two_stage_screens_then_repeats_cheap_finalists(monkeypatch, tmp_path):
    from evals import monthly
    monkeypatch.setenv("CVKIT_RESULTS", str(tmp_path))      # never the real results dir
    price = {"cheap-good": 0.0001, "cheap-bad": 0.0001, "pricey-good": 0.004, "mid-good": 0.0003}

    def fake_verify(key, model, jpg, claim, **kw):
        real = claim.label == "person"
        ans = real if model != "cheap-bad" else not real
        return vision.Verdict(model, True, real=ans, label="person" if ans else "none", people=1,
                              cost=price[model], seconds=1.0)

    monkeypatch.setattr(vision, "verify", fake_verify)
    monkeypatch.setattr(run, "estimate", lambda models, n: {m: price[m] * n for m in models})
    cases = [{"id": f"c{i}", "jpeg": b"", "camera": "x", "source": "s" if i % 2 else "t",
              "claim": {"label": "person" if i % 3 else "dog", "confidence": 0.5, "bbox": [0, 0, 1, 1]},
              "truth": {"real": bool(i % 3), "labels": ["person"] if i % 3 else ["none"], "people": None}}
             for i in range(30)]
    cfg = {"screen": {"cases": 10}, "final": {"models": 2, "passes": 3, "max_cost_per_1k": 1.0}}
    rec = monthly.two_stage("k", list(price), cases, cfg, budget=10.0)
    assert rec["screen"]["n_cases"] == 10 and len(rec["screen"]["summary"]) == 3   # pricey: too dear to screen
    assert rec["models"] == ["cheap-good", "mid-good"]          # bad excluded by quality
    assert rec["repeats"] == 3 and len(rec["results"]) == 2 * 30 * 3
    assert rec["pick"]["value"] == "cheap-good"
    assert {r["source"] for r in rec["results"]} == {"s", "t"}
    assert rec["summary"][0]["people"] is None and "by_source" in rec["summary"][0]


def test_rules_roundtrip_and_validation():
    rules = alerts.parse_rules(json.dumps([{"name": "a", "labels": ["Person"], "hours": "18:00-06:30"},
                                           {"name": "b", "labels": ["vehicle"], "enabled": False}]))
    assert rules[0].labels == ["person"] and rules[0].cameras == ["*"] and not rules[1].enabled
    assert alerts.parse_rules(alerts.dump_rules(rules))[1].name == "b"
    for bad in ([{"name": "", "labels": ["person"]}], [{"name": "x", "labels": ["ladder"]}],
                [{"name": "x", "hours": "6pm"}], [{"name": "x"}, {"name": "x"}], {"name": "x"}):
        try:
            alerts.parse_rules(json.dumps(bad))
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad}")


def test_disabled_rule_never_matches():
    r = alerts.Rule(labels=["person"], enabled=False)
    assert not r.matches("cam", "person", 0.9, True, dt.datetime(2026, 1, 1, 12, 0))


def test_console_index_query():
    from cvkit_verify import console
    ix = console.Index(cap=3)
    for i, (real, cam) in enumerate([(True, "a"), (False, "b"), (None, "a"), (True, "b")]):
        ix.add("events.verified.s." + cam, {"event_id": f"e{i}", "camera": cam, "real": real,
                                            "ts": f"2026-12-0{i + 1}T00:00:00+00:00", "claim": {"label": "person"}})
    ix.add("alerts.s.b", {"event_id": "e3", "rule": "r"})
    assert ix.order == ["e1", "e2", "e3"] and "e0" not in ix.events        # capped
    rows, _ = ix.query()
    assert [r["state"] for r in rows] == ["alert", "unverified", "rejected"]
    assert [r["event_id"] for r in ix.query(status="real")[0]] == ["e3"]   # alerted counts as real
    assert [r["event_id"] for r in ix.query(camera="a")[0]] == ["e2"]
    rows, more = ix.query(limit=1)
    assert more and [r["event_id"] for r in ix.query(before=rows[0]["event_id"])[0]] == ["e2", "e1"]
    assert [r["event_id"] for r in ix.query(review="false_alarm", reviews={"e1": {"mark": "false_alarm"}})[0]] == ["e1"]
    assert ix.query(label="animal")[0] == []
    ix.add("events.verified.s.a", {"event_id": "e4", "camera": "a", "real": True, "ts": "2026-12-05T00:00:00+00:00",
                                   "claim": {"label": "person"},
                                   "verdict": {"label": "person", "others": {"animal": 2, "kinds": ["2 dogs"]}}})
    assert [r["event_id"] for r in ix.query(label="animal")[0]] == ["e4"]      # dogs beside the person
    assert "e4" in [r["event_id"] for r in ix.query(label="person")[0]]


def test_prom_values():
    from cvkit_verify import console
    text = "# HELP x\nemd_disk_usage_bytes{camera=\"a\"} 10\nemd_disk_usage_bytes{camera=\"b\"} 2.5e3\nemd_other 4\n"
    assert console.prom_values(text, "emd_disk_usage_bytes") == [10.0, 2500.0]


def test_console_counts_and_analytics():
    import datetime as dt
    import time

    from cvkit_verify.console import Console, ConsoleConfig
    c = Console(ConsoleConfig())
    now = time.time()
    c.counts.add("events.motion.s1.camA", {"kind": "open", "ts": now - 100})
    c.counts.add("events.motion.s1.camA", {"kind": "close", "ts": now - 90})       # closes aren't counted
    c.counts.add("events.detect.s1.camA", {"kind": "start", "ts": dt.datetime.fromtimestamp(now - 80, dt.timezone.utc).isoformat(),
                                           "label": "person"})
    c.counts.add("events.detect.s1.camA", {"kind": "end", "ts": now - 70, "label": "person"})
    iso = dt.datetime.fromtimestamp(now - 50, dt.timezone.utc).isoformat()
    c.index.add("events.verified.s1.camA", {"event_id": "e1", "site": "s1", "camera": "camA", "ts": iso, "real": True})
    c.index.add("events.verified.s2.camB", {"event_id": "e2", "site": "s2", "camera": "camB", "ts": iso, "real": False})
    c.index.add("alerts.s1.camA", {"event_id": "e1"})
    c.reviews["e1"] = {"mark": "false_alarm"}
    a = c.analytics(days=1)
    assert a["funnel"]["camA"] == {"motion": 1, "hailo": 1, "real": 1, "rejected": 0, "unverified": 0, "hailo_only": 0,
                                   "alerts": 1, "correct": 0, "false_alarm": 1, "cost": 0.0, "calls": 0}
    assert a["funnel"]["camB"]["rejected"] == 1 and a["sites"] == ["s1", "s2"] and a["labels"] == {"person": 1}
    assert sum(a["total"]["hailo"]) == 1 and len(a["buckets"]) >= 24
    only = c.analytics(site="s2", days=1)
    assert list(only["funnel"]) == ["camB"]
    assert sum(c.analytics(days=3, bucket="day")["total"]["motion"]) == 1
    rows, _ = c.index.query(site="s1")
    assert [r["event_id"] for r in rows] == ["e1"]


def test_superres_crop_and_fallback(tmp_path, monkeypatch):
    import io

    import pytest

    from PIL import Image

    from cvkit_verify import superres
    monkeypatch.setattr(superres, "MODEL", str(tmp_path / "missing.onnx"))
    monkeypatch.setattr(superres, "_sess", None)
    buf = io.BytesIO()
    Image.new("RGB", (960, 540), (40, 90, 140)).save(buf, "JPEG")
    out, how = superres.zoom(buf.getvalue(), [0.4, 0.4, 0.5, 0.6])
    im = Image.open(io.BytesIO(out))
    assert how.startswith("Lanczos")
    assert im.width % 4 == 0 and 370 < im.width < 400      # just the box (96 px), times 4
    raw = Image.open(io.BytesIO(superres.crop(buf.getvalue(), [0.4, 0.4, 0.5, 0.6])))
    assert raw.size == (im.width // 4, im.height // 4)       # same region, unscaled, for the side-by-side view
    with pytest.raises(ValueError):
        superres.zoom(buf.getvalue(), [0.5, 0.5, 0.501, 0.501])


def test_cloud_off_hailo_decides_alerts_and_spends_nothing(monkeypatch):
    v = service.Verifier(service.Config(multi_box=False, rules=[alerts.Rule(labels=["person"], min_confidence=0.5, unverified=False)]))
    v.key = "k"
    v.cloud = {"enabled": False, "sample_pct": 0.0}
    monkeypatch.setattr(vision, "verify", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no call")))
    monkeypatch.setattr(alerts.Alerter, "push", lambda self, *a: [])
    js = FakeJS()
    asyncio.run(v.process(js, [start("axis-81-2", "person", 0.7, "e1"), start("axis-82-2", "dog", 0.9, "e2")]))
    ver = {d["event_id"]: d for s, d in js.published if s.startswith("events.verified.")}
    assert ver["e1"]["status"] == "hailo" and ver["e1"]["mode"] == "hailo" and ver["e1"]["real"] is None
    assert ver["e1"]["cost"] == 0 and v.spent == 0
    al = [d for s, d in js.published if s.startswith("alerts.")]
    assert len(al) == 1 and al[0]["status"] == "hailo" and al[0]["label"] == "person"   # dog: no rule


def test_cloud_off_samples_a_shadow_check(monkeypatch):
    v = service.Verifier(service.Config(multi_box=False, rules=[alerts.Rule(labels=["person"])]))
    v.key = "k"
    v.cloud = {"enabled": False, "sample_pct": 100.0}
    monkeypatch.setattr(vision, "verify", lambda key, model, jpg, claim, **kw: vision.Verdict(
        model, True, real=False, label="none", confidence=0.8, description="a coat on a hook", cost=0.0002))
    monkeypatch.setattr(alerts.Alerter, "push", lambda self, *a: [])
    js = FakeJS()

    async def go():
        await v.process(js, [start("axis-81-2", "person", 0.7, "e1")])
        await asyncio.gather(*v.tasks)
    asyncio.run(go())
    ver = [d for s, d in js.published if s.startswith("events.verified.")]
    assert len(ver) == 2 and "shadow" not in ver[0]
    assert ver[1]["shadow"]["real"] is False and ver[1]["cost"] == 0.0002 and ver[1]["status"] == "hailo"
    assert [d for s, d in js.published if s.startswith("alerts.")]       # the alert went out regardless
    assert v.spent == 0.0002


def test_dedupe_cost_only_on_the_checked_event(monkeypatch):
    v = service.Verifier(service.Config(multi_box=False, groups={"hall": ["a", "b"]}, rules=[]))
    v.key = "k"
    monkeypatch.setattr(vision, "verify", lambda key, model, jpg, claim, **kw: vision.Verdict(
        model, True, real=True, label="person", confidence=0.9, cost=0.001))
    js = FakeJS()
    asyncio.run(v.process(js, [start("a", "person", 0.6, "e1"), start("b", "person", 0.8, "e2")]))
    cost = {d["event_id"]: d["cost"] for s, d in js.published if s.startswith("events.verified.")}
    assert cost == {"e2": 0.001, "e1": 0}


def test_parse_cloud():
    assert service.parse_cloud('{"enabled": false, "sample_pct": 250}') == {"enabled": False, "sample_pct": 100.0}
    assert service.parse_cloud("{}") == {"enabled": True, "sample_pct": 0.0}
    import pytest
    with pytest.raises(ValueError):
        service.parse_cloud("[1]")


def test_console_cost_and_effectiveness():
    import datetime as dt
    import time

    from cvkit_verify.console import Console, ConsoleConfig
    c = Console(ConsoleConfig())
    iso = dt.datetime.fromtimestamp(time.time() - 3600, dt.timezone.utc).isoformat()
    ev = lambda eid, **k: {"event_id": eid, "site": "s1", "camera": "camA", "ts": iso,  # noqa: E731
                           "claim": {"label": "person"}, **k}
    c.index.add("events.verified.s1.camA", ev("e1", real=True, status="verified", cost=0.002))
    c.index.add("events.verified.s1.camA", ev("e2", real=True, status="verified", cost=0.002, dedupe_of="e1"))  # old copy
    c.index.add("events.verified.s1.camA", ev("e3", real=False, status="verified", cost=0.002))
    c.index.add("events.verified.s1.camA", ev("e4", real=None, status="hailo", mode="hailo", cost=0))
    c.index.add("events.verified.s1.camA", ev("e5", real=None, status="hailo", mode="hailo", cost=0.001,
                                              shadow={"real": True}))
    c.index.add("alerts.s1.camA", {"event_id": "e1"})
    c.index.add("alerts.s1.camA", {"event_id": "e4"})
    c.reviews["e3"] = {"mark": "correct"}          # the model rejected something real
    c.reviews["e4"] = {"mark": "false_alarm"}
    a = c.analytics(days=1)
    assert a["cost"]["total"] == 0.005 and a["cost"]["calls"] == 3
    assert a["cost"]["per_detection"] == round(0.004 / 3, 6)     # cloud-on spend over its 3 detections
    assert a["funnel"]["camA"]["hailo_only"] == 2
    cl, ha = a["effectiveness"]["cloud"], a["effectiveness"]["hailo"]
    assert (cl["checked"], cl["real"], cl["rejected"], cl["rejected_correct"], cl["alerts"]) == (3, 2, 1, 1, 1)
    assert (ha["events"], ha["alerts"], ha["false_alarm"], ha["shadow"], ha["shadow_real"]) == (2, 1, 1, 1, 1)
    rows, _ = c.index.query(status="hailo")
    assert [r["event_id"] for r in rows] == ["e5"]       # e4 alerted, so its state is "alert"


def test_fcm_message_shape():
    from cvkit_verify import fcm
    m = fcm.FCM.message("tok", "cvkit site1: person", "a person at the gate", {"event_id": "e1", "x": None},
                        "https://console/app/events/e1")["message"]
    assert m["token"] == "tok" and m["data"] == {"event_id": "e1"}
    assert m["webpush"]["fcm_options"]["link"].endswith("/events/e1") and m["android"]["priority"] == "high"
    assert fcm.device_key("tok") == fcm.device_key("tok") and len(fcm.device_key("tok")) == 40


def test_alerter_pushes_to_app_and_forgets_gone_devices(monkeypatch):
    sent = []

    class FakeFCM:
        def send(self, token, title, body, data=None, link=""):
            sent.append((token, link))
            return (False, "unregistered") if token == "old" else (True, "")

    monkeypatch.setenv("APP_URL", "https://console/app/")
    a = alerts.Alerter([])
    a.fcm = FakeFCM()
    a.devices = {"k1": {"token": "new"}, "k2": {"token": "old"}}
    sinks = a.push("t", "x", None, {"event_id": "e9", "site": "s"})
    assert sinks == ["app"] and a.gone == {"k2"}
    assert ("new", "https://console/app/events/e9") in sent


def test_camera_names_in_alerts(monkeypatch):
    from cvkit_verify import names
    assert names.label({"site1.a": "Front gate"}, "site1", "a") == "Front gate"
    assert names.label({}, "site1", "a") == "a"
    v = service.Verifier(service.Config(multi_box=False, rules=[alerts.Rule(labels=["person"])]))
    v.key = "k"
    v.names = {"site1.axis-81-2": "Hall"}
    monkeypatch.setattr(vision, "verify", lambda key, model, jpg, claim, **kw: vision.Verdict(
        model, True, real=True, label="person", confidence=0.9, description="someone"))
    titles = []
    monkeypatch.setattr(alerts.Alerter, "push", lambda self, title, *a: titles.append(title) or [])
    js = FakeJS()
    asyncio.run(v.process(js, [start("axis-81-2", "person", 0.7, "e1")]))
    al = [d for s, d in js.published if s.startswith("alerts.")][0]
    assert titles == ["cvkit site1: person on Hall"] and al["camera_names"] == ["Hall"] and al["cameras"] == ["axis-81-2"]


def test_thumbnail_shrinks_large_snapshots():
    import io
    from PIL import Image
    from cvkit_verify.console import thumbnail
    big = io.BytesIO()
    Image.new("RGB", (960, 540), (40, 90, 140)).save(big, "JPEG", quality=90)
    small = thumbnail(big.getvalue(), 320)
    assert Image.open(io.BytesIO(small)).size == (320, 180) and len(small) < len(big.getvalue())
    tiny = io.BytesIO(); Image.new("RGB", (200, 100)).save(tiny, "JPEG")
    assert thumbnail(tiny.getvalue(), 320) == tiny.getvalue()        # never upscales


def test_zoom_uses_the_box_drawn_on_the_snapshot():
    from cvkit_verify.console import snapshot_bbox
    assert snapshot_bbox({"Cvkit-Bbox": "[0.27, 0.146, 0.3049, 0.2614]"}) == [0.27, 0.146, 0.3049, 0.2614]
    assert snapshot_bbox({}) is None and snapshot_bbox(None) is None
    assert snapshot_bbox({"Cvkit-Bbox": "not json"}) is None and snapshot_bbox({"Cvkit-Bbox": "[1, 2]"}) is None


def test_console_config_role_and_sites(tmp_path):
    from cvkit_verify import console
    p = tmp_path / "c.toml"
    p.write_text('[console]\nrole = "reviewer"\nsites = ["s1"]\nverified_stream = ""\ndetect_stream = "EDGE_DETECT"\n')
    cfg = console.load(str(p))
    assert (cfg.role, cfg.sites, cfg.verified_stream, cfg.detect_stream) == ("reviewer", ["s1"], "", "EDGE_DETECT")
    assert console.load(str(tmp_path / "missing.toml")).role == "owner"     # default: today's behaviour
    p.write_text('[console]\nrole = "viewer"\nsites = ["demo"]\n')
    assert (console.load(str(p)).role, console.load(str(p)).sites) == ("viewer", ["demo"])
    p.write_text('[console]\nrole = "admin"\n')
    try:
        console.load(str(p))
        raise AssertionError("bad role accepted")
    except ValueError:
        pass


def test_console_events_from_detect_with_site_filter():
    from cvkit_verify.console import Console, ConsoleConfig, detect_event, state_of
    c = Console(ConsoleConfig(sites=["s1"]))
    c.events_from = "detect"
    start = {"event_id": "a1", "kind": "start", "site": "s1", "camera": "cam1", "ts": "2026-12-07T01:00:00+00:00",
             "label": "person", "confidence": 0.5, "max_confidence": 0.5, "bbox": [0, 0, 1, 1],
             "snapshot": {"subject": "snapshots.s1.cam1.a1"}}
    assert detect_event({**start, "kind": "end"}) is None
    c.add_detect("events.detect.s1.cam1", start)
    c.add_detect("events.detect.s2.cam9", {**start, "event_id": "b1", "site": "s2", "camera": "cam9"})
    c.add_detect("events.detect.s1.cam1", {"event_id": "a1", "kind": "end", "max_confidence": 0.8})
    assert list(c.index.events) == ["a1"]
    ev = c.index.events["a1"]
    assert state_of(ev, False) == "edge" and ev["claim"]["confidence"] == 0.8 and ev["snapshot"]["subject"].endswith("a1")
    rows, _ = c.index.query(status="edge")
    assert [r["event_id"] for r in rows] == ["a1"]
    c.counts.add("events.detect.s2.cam9", {"kind": "start", "ts": 1_765_000_000, "label": "person"})
    c.counts.add("events.detect.s1.cam1", {"kind": "start", "ts": 1_765_000_000, "label": "person"})
    assert {k[0] for k in c.counts.n} == {"s1"}
    a = c.analytics(days=30)
    assert a["sites"] == ["s1"]


def test_console_owner_saves_rules_where_cvkit_verify_never_ran():
    """On an edge's own NATS there's no KV cvkit_verify: an owner's first save creates it."""
    from aiohttp.test_utils import TestClient, TestServer
    from cvkit_verify.console import Console, ConsoleConfig

    class KV:
        def __init__(self):
            self.data = {}

        async def update(self, k, v, last=0):
            self.data[k] = v
            return 1

    class JS:
        made = None

        async def create_key_value(self, bucket, **_):
            JS.made = bucket
            return KV()

    async def go():
        c = Console(ConsoleConfig())
        c.js, c.vkv = JS(), None
        async with TestClient(TestServer(c.app())) as cl:
            r = await cl.get("/api/rules")
            assert (await r.json())["source"] == "config"
            r = await cl.put("/api/rules", json={"rules": [{"name": "r", "labels": ["person"]}], "revision": 0})
            assert r.status == 200, await r.text()
        assert JS.made == "cvkit_verify" and "rules" in c.vkv.data
        c.cfg.role = "reviewer"
        async with TestClient(TestServer(c.app())) as cl:
            r = await cl.put("/api/rules", json={"rules": [], "revision": 1})
            assert r.status == 403
            r = await cl.get("/api/rules")
            assert r.status == 200
    asyncio.run(go())


def test_out_of_credit_goes_hailo_only_then_retries(monkeypatch):
    v = service.Verifier(service.Config(multi_box=False, fallback="other/model", rules=[alerts.Rule(labels=["person"], min_confidence=0.5,
                                                                                   unverified=False)]))
    v.key = "k"
    calls = []

    def no_credit(key, model, jpg, claim, **kw):
        calls.append(model)
        return vision.Verdict(model, False, error="HTTP 402: insufficient credits")

    monkeypatch.setattr(vision, "verify", no_credit)
    monkeypatch.setattr(alerts.Alerter, "push", lambda self, *a: [])
    js = FakeJS()
    asyncio.run(v.process(js, [start("axis-81-2", "person", 0.7, "e1")]))
    assert calls == [v.model]                                   # no fallback call on the same key
    ver = [d for s, d in js.published if s.startswith("events.verified.")]
    assert ver[0]["status"] == "hailo" and ver[0]["reason"] == "cloud credit used up"
    assert len([d for s, d in js.published if s.startswith("alerts.")]) == 1   # the Hailo still alerts
    asyncio.run(v.process(js, [start("axis-81-3", "person", 0.8, "e2")]))
    assert calls == [v.model]                                   # while out of credit: no calls at all
    v.no_credit_until = 0                                       # retry window over
    monkeypatch.setattr(vision, "verify", lambda key, model, jpg, claim, **kw: vision.Verdict(
        model, True, real=True, label="person", confidence=0.9))
    asyncio.run(v.process(js, [start("axis-81-12", "person", 0.8, "e3")]))
    assert [d for s, d in js.published if s.startswith("events.verified.")][-1]["status"] == "verified"


def test_mp4_frame_table_and_clip_ranges():
    import shutil
    import subprocess
    import tempfile
    if not shutil.which("ffmpeg"):
        pytest.skip("needs ffmpeg to make a test clip")
    from cvkit_verify import mp4frames
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "c.mp4")
        # uneven frame times like the edge's (arrival-stamped): variable frame rate from a setpts expression
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=10", "-t", "2",
                        "-vf", "setpts='N/10/TB+if(eq(mod(N,3),1),0.02/TB,0)'", "-fps_mode", "vfr",
                        "-c:v", "libx264", "-g", "5", "-bf", "2", "-pix_fmt", "yuv420p", "-movflags", "+faststart", out],
                       check=True)
        data = open(out, "rb").read()
        probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "frame=pts_time,key_frame",
                                "-of", "csv=p=0", out], capture_output=True, text=True, check=True).stdout.split()
    want = sorted(float(x.split(",")[1]) for x in probe)
    keys = [i for i, x in enumerate(sorted(probe, key=lambda r: float(r.split(",")[1]))) if x.split(",")[0] == "1"]
    f = mp4frames.frames(data)
    assert len(f["times"]) == len(want) == 20
    assert all(abs(a - b) < 1e-3 for a, b in zip(f["times"], want))    # B-frames reordered, edit list applied
    assert f["keys"] == keys
    with pytest.raises(ValueError):
        mp4frames.frames(b"\x00\x00\x00\x08free")
