"""Health page history: heartbeats -> chart points, counter rates, restarts, thinning and saving."""
import json

from cvkit_verify.healthhist import History, point


def hb(t, published=0, dropped=0, **tier1):
    return {"site": "s", "edge": "e", "_received": t, "published": published,
            "tier1": {"slots": 4, "dropped": dropped, **tier1}, "sys": {"cpu_proc_pct": 120.0},
            "cameras": {"a": {"state": "playing", "gate": "open", "tier1_fps": 5, "fps": 10},
                        "b": {"state": "reconnecting"}}}


def test_point_flattens_gauges_and_counts_cameras():
    p = point(hb(100, busy_avg=2.5, model_busy=0.9), None)
    assert p["cpu_proc"] == 120.0 and p["busy_avg"] == 2.5 and p["model_busy"] == 0.9 and p["slots"] == 4
    assert (p["cams"], p["playing"], p["gates_open"], p["tier1_fps"], p["cam_fps"]) == (2, 1, 1, 5, 10)
    assert p["events_pm"] is None and p["net_rx"] is None    # no previous beat; field missing


def test_counters_become_per_minute_rates_and_survive_restarts():
    a, b, c = hb(0, published=10, dropped=0), hb(30, published=40, dropped=5), hb(60, published=3, dropped=0)
    assert point(b, a)["events_pm"] == 60.0 and point(b, a)["dropped_pm"] == 10.0
    assert point(c, b)["events_pm"] == 6.0                   # counter went down: the edge restarted


def test_history_series_thins_keeping_peaks():
    h = History()
    for i in range(100):
        h.add(hb(i * 30, published=i, busy_peak=(9 if i == 50 else 1), busy_avg=1.0))
    h.add(hb(99 * 30))                                       # same time again: ignored
    s = h.series("s.e", max_points=10)
    assert len(s["t"]) == 10 and max(s["busy_peak"]) == 9 and set(s["busy_avg"]) == {1.0}
    assert h.series("s.e", since=90 * 30)["t"][0] == 90 * 30


def test_history_drops_points_older_than_a_day():
    h = History()
    h.add(hb(0))
    h.add(hb(25 * 3600))
    assert h.series("s.e")["t"] == [25 * 3600]


def test_dump_and_load_round_trip_at_two_minute_resolution():
    h = History()
    for i in range(20):
        h.add(hb(i * 30, busy_avg=float(i)))
    raw = h.dump("s.e")
    assert len(json.loads(raw)["rows"]) == 5                 # 10 minutes -> one row per 2 minutes
    h2 = History()
    h2.add(hb(10_000))
    h2.load("s.e", raw)
    s = h2.series("s.e")
    assert len(s["t"]) == 6 and s["t"][-1] == 10_000 and s["busy_avg"][0] == 0.0
