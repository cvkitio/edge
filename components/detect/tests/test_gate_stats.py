import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import gate_stats  # noqa: E402


def m(cam, kind, ts, open_s=0.0, reason="floor x2.4", mode="on"):
    return {"site": "s", "camera": cam, "kind": kind, "ts": ts, "open_s": open_s, "reason": reason, "mode": mode}


def test_duty_yield_and_capped():
    motion = [m("a", "open", 100), m("a", "close", 110, 10),
              m("a", "open", 200, reason="z=4.5"), m("a", "close", 320, 120),
              m("a", "open", 900), m("a", "close", 905, 5)]
    detects = [{"site": "s", "camera": "a", "kind": "start", "ts": 104.0},
               {"site": "s", "camera": "a", "kind": "end", "ts": 109.0}]
    r = gate_stats.analyse(motion, detects, 100, 1100)["cameras"]["s/a"]
    assert r["opens"] == 3 and r["capped"] == 1
    assert r["duty"] == round(135 / 1000, 4)
    assert r["yield"] == round(1 / 3, 3)
    assert r["by_floor"] == round(2 / 3, 3)
    assert r["missed"] is None          # only shadow mode can tell a miss


def test_shadow_misses_and_load_test_copies_dropped():
    motion = [m("a", "open", 100, mode="shadow"), m("a", "close", 110, 10, mode="shadow"),
              m("a-2", "open", 100), m("a-2", "close", 200, 100)]
    detects = [{"site": "s", "camera": "a", "kind": "start", "ts": 105.0},
               {"site": "s", "camera": "a", "kind": "start", "ts": 500.0}]
    rep = gate_stats.analyse(motion, detects, 100, 1100)
    assert set(rep["cameras"]) == {"s/a"}
    assert rep["cameras"]["s/a"]["missed"] == 1


def test_camera_added_late_is_measured_from_first_message():
    motion = [m("b", "open", 900), m("b", "close", 950, 50)]
    r = gate_stats.analyse(motion, [], 0, 1000)["cameras"]["s/b"]
    assert r["duty"] == 0.5
