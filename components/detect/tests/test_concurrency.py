"""Concurrent detections: the arithmetic behind the Health page's concurrency charts, and a load test of the
shared model showing where Tier 1 saturates (more concurrent cameras -> more lock wait, not more runs)."""
import threading
import time

import numpy as np
import pytest

from cvkit_detect import concurrency, sysmetrics
from cvkit_detect.concurrency import InferStats, Occupancy, pct


def test_occupancy_is_time_weighted_with_peaks():
    o = Occupancy(now=0)
    o.change(2, 0, now=0)       # 2 slots busy for 10 s
    o.change(4, 3, now=10)      # 4 busy, 3 waiting for 5 s
    o.change(1, 0, now=15)      # 1 busy for 5 s
    w = o.take(now=20)
    assert w == {"busy_avg": round((2 * 10 + 4 * 5 + 1 * 5) / 20, 2), "busy_peak": 4, "waiting_peak": 3}
    # the next window starts from the current state, not zero
    assert o.take(now=30) == {"busy_avg": 1.0, "busy_peak": 1, "waiting_peak": 0}


def test_infer_stats_rates_percentiles_and_model_busy():
    s = InferStats(now=0)
    for i in range(10):
        s.start()
        s.record(wait_s=0.01 * i, run_s=0.05)
    w = s.take(now=1.0)
    assert w["runs_per_s"] == 10 and w["infer_ms"] == 50.0 and w["infer_p95_ms"] == 50.0
    assert w["wait_ms"] == 45.0 and w["wait_p95_ms"] == 90.0
    assert w["model_busy"] == 0.5          # 10 runs x 50 ms in 1 s
    assert s.take(now=2.0)["runs_per_s"] == 0 and s.take(now=3.0)["infer_ms"] is None


def test_inflight_peak_counts_frames_asking_at_once():
    s = InferStats(now=0)
    for _ in range(3):
        s.start()
    s.record(0, 0.01)
    assert s.take(now=1)["inflight_peak"] == 3
    assert s.take(now=2)["inflight_peak"] == 2     # two still in flight carry over


def test_percentile_nearest_rank():
    xs = [float(x) for x in range(1, 101)]
    assert pct(xs, 50) == 50 and pct(xs, 95) == 95 and pct(xs, 100) == 100 and pct([3.0], 95) == 3.0


class SleepySession:
    """Stands in for onnxruntime: each run takes run_s, and no two may overlap (like run() behind the lock)."""

    def __init__(self, run_s: float):
        self.run_s, self.active, self.overlap = run_s, 0, False

    def run(self, _outputs, _feeds):
        self.active += 1
        self.overlap |= self.active > 1
        time.sleep(self.run_s)
        self.active -= 1
        return [np.zeros((1, 84, 85), np.float32)]      # yolox layout for 64x64 (8/16/32 strides), nothing found


def fake_detector(run_s: float):
    from cvkit_detect.detectors.onnx import OnnxDetector
    d = OnnxDetector.__new__(OnnxDetector)
    d.format, d.labels, d.score_threshold, d.iou_threshold = "yolox", ["person"] * 80, 0.3, 0.45
    d.session, d.input_name, d.input_size, d._lock = SleepySession(run_s), "images", (64, 64), threading.Lock()
    return d


def load(n_cams: int, run_s: float = 0.02, seconds: float = 1.0) -> dict:
    """n_cams cameras each sending frames to the one shared model as fast as it takes them."""
    d, frame, stop = fake_detector(run_s), np.zeros((64, 64, 3), np.uint8), time.monotonic() + seconds
    concurrency.INFER.take()

    def cam():
        while time.monotonic() < stop:
            d.detect(frame)
    ts = [threading.Thread(target=cam) for _ in range(n_cams)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not d.session.overlap, "model runs overlapped: the lock didn't serialise them"
    return concurrency.INFER.take()


@pytest.mark.parametrize("n", [1, 2, 4, 8])
def test_shared_model_saturates_and_lock_wait_grows_with_concurrent_cameras(n):
    w = load(n)
    cap = 1 / 0.02                                      # runs/s the serialised model can do at 20 ms a run
    assert 0.6 * cap <= w["runs_per_s"] <= 1.05 * cap   # never more than the model can do, however many cameras
    assert w["inflight_peak"] == n
    if n == 1:
        assert w["wait_p95_ms"] < 5                     # nobody to wait for
    else:
        assert w["model_busy"] >= 0.8                   # saturated: this is the bottleneck the Health page shows
        assert w["wait_ms"] >= 0.5 * (n - 1) * 20       # each frame waits for roughly everyone ahead of it


def test_more_cameras_do_not_add_throughput_only_wait():
    one, eight = load(1), load(8)
    assert eight["runs_per_s"] <= one["runs_per_s"] * 1.15
    assert eight["wait_ms"] > 5 * max(one["wait_ms"], 1)


def test_sysmetrics_reads_proc_and_cgroup(tmp_path):
    proc, cg = tmp_path / "proc", tmp_path / "cg"
    (proc / "net").mkdir(parents=True)
    (proc / "self").mkdir()
    cg.mkdir()
    (proc / "stat").write_text("cpu  100 0 100 700 100 0 0 0 0 0\ncpu0 1 2 3\n")
    (proc / "net" / "dev").write_text("Inter-|\n face |\n    lo: 999 0 0 0 0 0 0 0 999 0\n  eth0: 1000 0 0 0 0 0 0 0 500 0\n")
    (proc / "meminfo").write_text("MemTotal:  1000 kB\nMemAvailable:  250 kB\n")
    (proc / "self" / "status").write_text("Name: x\nVmRSS:   2048 kB\n")
    (cg / "cpu.max").write_text("600000 100000\n")
    (cg / "memory.max").write_text("2000000000\n")
    (cg / "memory.current").write_text("500000000\n")
    clips = tmp_path / "clips"
    clips.mkdir()
    (clips / "a.mp4").write_bytes(b"\0" * 3_000_000)
    s = sysmetrics.SysSampler(str(clips), proc=str(proc), cgroup=str(cg))
    (proc / "stat").write_text("cpu  200 0 200 750 150 0 0 0 0 0\n")               # +200 busy of +300 total
    (proc / "net" / "dev").write_text("Inter-|\n face |\n    lo: 5000 0 0 0 0 0 0 0 5000 0\n  eth0: 126000 0 0 0 0 0 0 0 63000 0\n")
    s._t -= 1.0                                                                       # one second later
    m = s.sample()
    assert m["cpu_host_pct"] == pytest.approx(66.7, abs=0.1)
    assert m["net_rx_kbps"] == pytest.approx(1000, rel=0.02) and m["net_tx_kbps"] == pytest.approx(500, rel=0.02)
    assert m["mem_host_pct"] == 75.0 and m["rss_mb"] == pytest.approx(2.1, abs=0.01)
    assert m["cpu_limit_cores"] == 6.0 and m["mem_limit_mb"] == 2000 and m["mem_cg_pct"] == 25.0
    assert m["clips_mb"] == 3 and 0 <= m["disk_pct"] <= 100


def test_sysmetrics_missing_proc_reports_what_it_can(tmp_path):
    m = sysmetrics.SysSampler(None, proc=str(tmp_path / "nope"), cgroup=str(tmp_path / "nope")).sample()
    assert "cpu_proc_pct" in m and "cores" in m
    assert not {"cpu_host_pct", "net_rx_kbps", "mem_host_pct", "cpu_limit_cores"} & set(m)


def test_bench_concurrency_sweep_reports_each_level(monkeypatch):
    from cvkit_detect import bench
    d, frame = fake_detector(0.01), np.zeros((64, 64, 3), np.uint8)
    rows = [bench.sweep(d, [frame], n, 0.4) for n in (1, 4)]
    assert [r["cameras_at_once"] for r in rows] == [1, 4]
    assert rows[1]["wait_ms"] > rows[0]["wait_ms"] and rows[1]["runs_per_s"] <= rows[0]["runs_per_s"] * 1.2
