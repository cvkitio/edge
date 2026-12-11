"""Record and replay of vision verdicts (replay.py) for looped footage such as the public demo."""

import asyncio
import io
import json
import random

import pytest
from PIL import Image, ImageDraw

from cvkit_verify import alerts, replay, service, vision


def scene(obj_xy=(300, 200), obj="person", seed=1, w=640, h=360, noise=0):
    """A fixed background (the same "camera") with one object drawn on it; ``noise`` adds encoding-like grain."""
    rnd = random.Random(seed)
    im = Image.new("RGB", (w, h), (90, 110, 90))
    d = ImageDraw.Draw(im)
    for _ in range(25):   # the static scene: buildings, a road
        x, y = rnd.randrange(w), rnd.randrange(h)
        d.rectangle([x, y, x + rnd.randrange(20, 120), y + rnd.randrange(10, 60)],
                    fill=tuple(rnd.randrange(40, 220) for _ in range(3)))
    x, y = obj_xy
    if obj == "person":
        d.ellipse([x + 8, y, x + 22, y + 14], fill=(240, 200, 170))
        d.rectangle([x + 5, y + 14, x + 25, y + 50], fill=(20, 40, 160))
        d.rectangle([x + 7, y + 50, x + 23, y + 70], fill=(30, 30, 30))
    else:   # a car-ish blob: wide, low, two-tone
        d.rectangle([x - 10, y + 30, x + 50, y + 60], fill=(200, 20, 20))
        d.rectangle([x, y + 15, x + 35, y + 32], fill=(240, 240, 250))
    if noise:
        px = im.load()
        nr = random.Random(seed * 7 + noise)
        for _ in range(w * h // 20):
            i, j = nr.randrange(w), nr.randrange(h)
            r, g, b = px[i, j]
            k = nr.randrange(-noise, noise + 1)
            px[i, j] = (max(0, min(255, r + k)), max(0, min(255, g + k)), max(0, min(255, b + k)))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=80)
    return buf.getvalue()


def box(xy, w=640, h=360):
    x, y = xy
    return [x / w, y / h, (x + 30) / w, (y + 72) / h]


def feats(xy, obj="person", **kw):
    return replay.features(scene(xy, obj, **kw), box(xy))


def test_dhash_identical_and_hamming_bounds():
    j = scene()
    a, b = replay.features(j, box((300, 200))), replay.features(j, box((300, 200)))
    assert a == b and replay.score(a, b) == 0
    assert len(a["crop"]) == 16 and len(a["frame"]) == 64
    assert replay.hamming("ff", "00") == 1.0 and replay.hamming("f0", "f0") == 0.0
    assert replay.iou([0, 0, 1, 1], [0, 0, 1, 1]) == 1.0 and replay.iou([0, 0, .1, .1], [.5, .5, .6, .6]) == 0.0


def test_the_same_moment_next_loop_is_near_a_different_moment_is_not():
    rec = feats((300, 200))
    again = feats((302, 201), noise=12)          # next pass: a frame later, re-encoded grain
    elsewhere = feats((80, 250))                  # the same person somewhere else in the loop
    other_obj = feats((300, 200), obj="car")      # something else passing the same spot
    near = replay.CacheConfig().near
    assert replay.score(again, rec) < near
    assert replay.score(elsewhere, rec) > near
    assert replay.score(other_obj, rec) > replay.score(again, rec)


def verdict(desc="A person in blue walks past", real=True, label="person", matches=()):
    return vision.Verdict("google/some-model", True, real=real, label=label, people=1, confidence=0.9,
                          description=desc, cost=0.0004, others={"vehicle": 1, "kinds": ["1 parked car"]},
                          matches=list(matches))


def test_lookup_hit_nearest_and_miss(tmp_path):
    c = replay.VisionCache(replay.CacheConfig(mode="replay", path=str(tmp_path / "c.jsonl"), loose=0.6))
    rec = feats((300, 200))
    c.add(replay.entry("cam1", "person", "p1", rec, verdict(), "e1"))
    e, kind, _ = c.lookup("cam1", "person", "p1", feats((301, 200), noise=8))
    assert kind == "hit" and e["event_id"] == "e1"
    assert c.lookup("cam2", "person", "p1", rec)[1] == "miss"         # another camera's recordings never answer
    assert c.lookup("cam1", "vehicle", "p1", rec)[1] == "miss"        # nor another label family
    assert c.lookup("cam1", "person", "p2", rec)[1] == "miss"         # nor another prompt (rules changed)
    assert c.lookup("cam1", "person", "p1", feats((80, 250)))[1] == "nearest"   # within loose only
    c.cfg.loose = 0
    assert c.lookup("cam1", "person", "p1", feats((80, 250)))[1] == "miss"
    # persisted, and read back the same
    c2 = replay.VisionCache(replay.CacheConfig(mode="replay", path=str(tmp_path / "c.jsonl")))
    assert c2.load_file() == 1 and c2.spent == pytest.approx(0.0004)
    assert c2.lookup("cam1", "person", "p1", rec)[1] == "hit"


def test_prompt_key_follows_watch_phrases_not_rule_names():
    a = vision.Claim("person", .8, [0, 0, 1, 1], questions={"Delivery": "a van or truck"})
    b = vision.Claim("person", .8, [0, 0, 1, 1], questions={"Vans": " a van  or truck"})
    c = vision.Claim("person", .8, [0, 0, 1, 1], questions={"Delivery": "a dog"})
    assert replay.prompt_key(a) == replay.prompt_key(b) != replay.prompt_key(c)
    assert replay.prompt_key(vision.Claim("person", .8, [0, 0, 1, 1])) != replay.prompt_key(a)


def test_verdict_from_recomputes_answers_and_marks_replayed():
    f = feats((300, 200))
    e = replay.entry("cam1", "vehicle", "p", f, verdict(label="vehicle", matches=["a van or truck"]), "e1")
    claim = vision.Claim("truck", .8, box((300, 200)), "cam1", questions={"Delivery van": "a van or truck",
                                                                          "Dogs": "a dog"})
    v = replay.verdict_from(e, claim, "hit", 0.05)
    assert v.ok and v.real and v.label == "vehicle" and v.cost == 0
    assert v.answers == {"Delivery van": True, "Dogs": False} and v.matches == ["a van or truck"]
    assert v.cached["source"] == "replay" and v.cached["of"] == "e1" and v.cached["match"] == "hit"
    assert "cached" not in v.to_dict()


def test_cache_config_validation():
    assert replay.CacheConfig.from_dict(None).mode == "off"
    with pytest.raises(ValueError):
        replay.CacheConfig.from_dict({"mode": "sometimes", "path": "x"})
    with pytest.raises(ValueError):
        replay.CacheConfig.from_dict({"mode": "replay"})


# -- the service in replay and record mode -------------------------------------
class LoopJS:
    """Snapshots by event id, as the looped feed would give them."""
    def __init__(self, snaps):
        self.snaps, self.published = snaps, []

    async def get_last_msg(self, stream, subject, direct=False):
        class M:
            pass
        m = M()
        m.data = self.snaps[subject.rsplit(".", 1)[1]]
        return m

    async def publish(self, subject, data, headers=None):
        self.published.append((subject, json.loads(data)))


def ev(eid, xy, label="person", cam="cam1"):
    return {"kind": "start", "site": "demo", "camera": cam, "label": label, "max_confidence": 0.7, "bbox": box(xy),
            "event_id": eid, "ts": "2026-12-11T00:00:00+00:00", "snapshot": {"subject": f"snapshots.demo.{cam}.{eid}"}}


RULES = [alerts.Rule(name="Delivery van", labels=["vehicle"], watch_for="a van or truck", unverified=False),
         alerts.Rule(name="Person", labels=["person"], unverified=False, cooldown_s=0)]


def test_record_then_replay_with_zero_model_calls(tmp_path, monkeypatch):
    path = str(tmp_path / "cache.jsonl")
    calls = []

    def fake_verify(key, model, jpg, claim, **kw):
        calls.append(claim)
        v = vision.Verdict(model, True, real=True, label=vision.FAMILY[claim.label], people=1, confidence=0.9,
                           description=f"seen {claim.label}", cost=0.0005)
        v.matches = vision.phrases(claim) if claim.label == "truck" else []
        v.answers = {n: claim.label == "truck" for n in claim.questions}
        return v

    monkeypatch.setattr(vision, "verify", fake_verify)
    monkeypatch.setattr(alerts.Alerter, "push", lambda self, *a: (_ for _ in ()).throw(AssertionError("no push")))
    loop1 = {"a1": scene((300, 200)), "a2": scene((100, 150), "car")}
    rec = service.Verifier(service.Config(rules=RULES, push=False, batch_window_s=0,
                                          vision_cache=replay.CacheConfig(mode="record", path=path, max_usd=1)))
    rec.key = "k"
    js = LoopJS(loop1)
    asyncio.run(rec.process(js, [ev("a1", (300, 200)), ev("a2", (100, 150), "truck")]))
    assert len(calls) == 2 and rec.cache.count == 2
    # record is resumable: a repeat of a recorded moment is answered from the file, not the model
    js.snaps["a3"] = scene((301, 201), noise=10)
    asyncio.run(rec.process(js, [ev("a3", (301, 201))]))
    assert len(calls) == 2

    # second loop, replay: every model path is booby-trapped
    monkeypatch.setattr(vision, "verify", lambda *a, **k: (_ for _ in ()).throw(AssertionError("model called")))
    rp = service.Verifier(service.Config(rules=RULES, push=False,
                                         vision_cache=replay.CacheConfig(mode="replay", path=path)))
    rp.cache.load_file()
    assert rp.key == ""
    loop2 = {"b1": scene((302, 201), noise=12), "b2": scene((101, 151), "car", noise=12), "b3": scene((500, 40), seed=2)}
    js2 = LoopJS(loop2)
    asyncio.run(rp.process(js2, [ev("b1", (302, 201)), ev("b2", (101, 151), "truck"), ev("b3", (500, 40), cam="cam2")]))
    out = {d["event_id"]: d for s, d in js2.published if s.startswith("events.verified.")}
    assert out["b1"]["status"] == "verified" and out["b1"]["verdict"]["description"] == "seen person"
    assert out["b1"]["replayed"]["source"] == "replay" and out["b1"]["replayed"]["of"] == "a1"
    assert out["b1"]["cost"] == 0
    assert out["b3"]["status"] == "unverified" and out["b3"]["reason"] == "no recorded verdict"
    assert out["b3"]["replayed"] is None
    al = {d["rule"]: d for s, d in js2.published if s.startswith("alerts.")}
    assert set(al) == {"Delivery van", "Person"}                    # the watch phrase answer came from the recording
    assert al["Delivery van"]["matched"] == "a van or truck" and al["Delivery van"]["replayed"]
    assert al["Delivery van"]["sinks"] == []
    assert rp.stats["calls"] == 0 and rp.stats["replay_hit"] == 2 and rp.stats["replay_miss"] == 1


def test_record_stops_at_its_spend_cap(tmp_path, monkeypatch):
    path = str(tmp_path / "cache.jsonl")
    calls = []

    def fake_verify(key, model, jpg, claim, **kw):
        calls.append(1)
        return vision.Verdict(model, True, real=True, label="person", confidence=0.9, description="x", cost=0.6)

    monkeypatch.setattr(vision, "verify", fake_verify)
    snaps = {f"e{i}": scene((40 + 120 * i, 100)) for i in range(4)}
    cfg = service.Config(rules=RULES, push=False, vision_cache=replay.CacheConfig(mode="record", path=path, max_usd=1.0))
    v = service.Verifier(cfg)
    v.key = "k"
    js = LoopJS(snaps)
    for i in range(4):   # separate windows, so each is its own check
        asyncio.run(v.process(js, [ev(f"e{i}", (40 + 120 * i, 100))]))
    assert len(calls) == 2                       # 0.6, 1.2: over the $1 cap, no third call
    # a rerun reads what was spent from the file and stays stopped
    v2 = service.Verifier(cfg)
    v2.key = "k"
    v2.cache.load_file()
    asyncio.run(v2.process(js, [ev("e3", (400, 100))]))
    assert len(calls) == 2
    last = [d for s, d in js.published if s.startswith("events.verified.")][-1]
    assert last["status"] == "unverified" and last["reason"] == "recording budget used"


def test_load_config_with_vision_cache_and_rules(tmp_path):
    p = tmp_path / "verify.toml"
    p.write_text('push = false\nrules_from_config = true\n[vision_cache]\nmode = "replay"\npath = "/x.jsonl"\n'
                 '[[alert]]\nname = "Vans"\nlabels = ["vehicle"]\nwatch_for = "a van"\nrearm_s = 600\n')
    cfg = service.load(str(p))
    assert cfg.vision_cache.mode == "replay" and not cfg.push and cfg.rules_from_config
    assert cfg.rules[0].watch_for == "a van" and cfg.rules[0].rearm_s == 600


def test_residual_folds_into_half_a_loop():
    assert replay.residual(1000.0 + 3 * 300 + 0.4, 1000.0, 300) == pytest.approx(0.4)
    assert replay.residual(1000.0 + 2 * 300 - 0.4, 1000.0, 300) == pytest.approx(-0.4)
    assert replay.residual(1000.0 + 150.5, 1000.0, 300) == pytest.approx(-149.5)


def test_loop_position_picks_the_same_moment_among_lookalikes():
    """Two people pass the same spot 40 s apart in a 300 s loop: the loop position says which one this is."""
    c = replay.VisionCache(replay.CacheConfig(mode="replay", path="", loops={"cam1": 300.0}))
    f = feats((300, 200))
    c._add(replay.entry("cam1", "person", "p", f, verdict("first walker"), "e1", "2026-12-11T00:00:10+00:00"))
    c._add(replay.entry("cam1", "person", "p", f, verdict("second walker"), "e2", "2026-12-11T00:00:50+00:00"))
    again = feats((303, 201), noise=10)
    e, kind, _ = c.lookup("cam1", "person", "p", again, "2026-12-11T00:25:50.3+00:00")   # 5 loops later, +0.3 s
    assert kind == "hit" and e["event_id"] == "e2"
    e, kind, _ = c.lookup("cam1", "person", "p", again, "2026-12-11T00:25:10.2+00:00")
    assert kind == "hit" and e["event_id"] == "e1"
    # half a minute off in the loop, same look: not the same moment
    assert c.lookup("cam1", "person", "p", again, "2026-12-11T00:25:30+00:00")[1] == "miss"


def test_phase_follows_drift_and_reanchors_after_a_restart():
    c = replay.VisionCache(replay.CacheConfig(mode="replay", path="", loops={"cam1": 300.0}))
    spots = [(60, 100), (300, 200), (500, 80), (200, 250)]
    t0 = 1_800_000_000.0
    for i, xy in enumerate(spots):
        c._add(replay.entry("cam1", "person", "p", feats(xy), verdict(f"walker {i}"), f"e{i}",
                            dt_iso(t0 + 60 * i)))
    # the stream server restarted the feed: every moment now comes 97 s later in the loop
    shift = 97.0
    got = [c.lookup("cam1", "person", "p", feats(xy), dt_iso(t0 + 3000 + 60 * i + shift)) for i, xy in enumerate(spots)]
    assert all(k == "miss" for _, k, _ in got[:2])                     # nothing at those loop positions...
    assert c.phases["cam1"].drift == pytest.approx(shift, abs=0.01)   # ...but three clear lookalikes agree on the shift
    e, kind, _ = c.lookup("cam1", "person", "p", feats(spots[3]), dt_iso(t0 + 3000 + 60 * 3 + shift + 300))
    assert kind == "hit" and e["event_id"] == "e3"


def dt_iso(t: float) -> str:
    import datetime as dt
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat()
