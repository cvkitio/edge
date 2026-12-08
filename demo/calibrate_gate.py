"""Calibrate the Tier 0 motion gate for each demo feed, and write it into feeds.json as the feed's "gate".

Why: these feeds are re-encodes of grainy, often upscaled recordings. With nothing moving, their P-frames still
swing 2-3x from frame to frame (150-600 B at 640x360), and duplicate frames from the frame-rate conversion drop
to 35-60 B and drag the quiet floor down. The default floor rule (2x the floor and 100 B above it, tuned on Axis
sub-streams whose quiet P-frames are small and steady) reads that grain as motion: empty scenes kept the gate
open 93-98% of the time. Each feed loops the same footage forever, so its gate can be tuned on exactly what it
will replay, the way an install-time calibration would tune a real camera.

For every feed it:
1. reads each encoded frame's size and type (ffprobe), which is all Tier 0 sees;
2. runs Tier 1 offline for ground truth: YOLOX-tiny (ONNX, CPU) at 5 fps with cvkit-detect's tracker and event
   rules, over min(feed, --seconds);
3. replays the frames, looped to --seconds, through cvkit-detect's MotionGate, with Tier 1 feedback from that
   truth, for floor_min_bytes x relearn_idle_s (floor_ratio 1.5);
4. keeps the setting with the lowest gate duty that still lets through at least 95% of the events the default
   gate does (feeds with no events: the lowest duty with floor_min_bytes <= --cap).

    PYTHONPATH=components/detect uv run --with onnxruntime --with opencv-python-headless --with numpy \\
        python demo/calibrate_gate.py --demo <demo> --model yolox_tiny.onnx --lib libemd_inspector.so -j 6

Then run make_configs.py again. Truth and frame sizes are cached in <demo>/calib/, so a re-run only redoes the
search (delete a feed's files there after re-encoding it). ffprobe is build tooling here, never shipped.
"""

from __future__ import annotations

import argparse
import bisect
import json
import os
import statistics as st
import subprocess
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace

MARGINS = [200, 300, 400, 500, 600, 800, 1000, 1200, 1600, 2000]
RELEARN = [0.0, 10.0, 30.0]


def frames(path: str) -> list[tuple[float, int, bool]]:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "packet=pts_time,size,flags", "-of", "csv=p=0", path],
                         capture_output=True, text=True, check=True).stdout
    rows = [r.split(",") for r in out.splitlines()]
    return [(float(r[0]), int(r[1]), r[2].startswith("K")) for r in rows if len(r) >= 3 and r[0] != "N/A"]


def truth(path: str, model: str, seconds: float) -> dict:
    """Tier 1 events and per-frame "a track is moving" from YOLO at 5 fps, as cvkit-detect would report them."""
    import cv2
    from cvkit_detect.bench import letterbox
    from cvkit_detect.detectors.onnx import OnnxDetector
    from cvkit_detect.events import Detection, EventTracker
    from cvkit_detect.geometry import unletterbox
    from cvkit_detect.tracker import IoUTracker
    det = OnnxDetector(model, "yolox", ("CPU",), threads=2)
    w, h = det.input_size
    cap = cv2.VideoCapture(path)
    fps = cap.get(cv2.CAP_PROP_FPS) or 10
    step, i = max(1, round(fps / 5)), 0
    trk, et, events, moving = IoUTracker(), EventTracker(), {}, []
    while True:
        ok, f = cap.read()
        t = i / fps
        i += 1
        if not ok or t > seconds:
            break
        if (i - 1) % step:
            continue
        raw = [r for r in det.detect(letterbox(f, (w, h))) if r.confidence >= 0.3]
        dets = [Detection(d.track_id, d.label, d.confidence, unletterbox(d.bbox, (f.shape[1], f.shape[0]), (w, h)))
                for d in trk.update(raw)]
        for e in et.update(t, dets):
            cur = events.setdefault(e.event_id, [e.first_seen, e.last_seen])
            cur[0], cur[1] = min(cur[0], e.first_seen), max(cur[1], e.last_seen)
        moving.append((round(t, 2), et.moving(t)))
    for e in et.flush():
        events.setdefault(e.event_id, [e.first_seen, e.last_seen])[1] = e.last_seen
    return {"events": sorted(events.values()), "moving": moving}


def looped(rows, seconds):
    out, off, dur = [], 0.0, rows[-1][0] - rows[0][0] + 0.1
    while True:
        for t, n, k in rows:
            tt = off + t - rows[0][0]
            if tt > seconds:
                return out, dur
            out.append((tt, n, k))
        off += dur


def simulate(trace, events, moving, cfg, lib) -> tuple[float, int, int]:
    """(duty, events let through, events) for one looped feed."""
    from cvkit_detect.motion import MotionGate
    g, ivs, start = MotionGate(cfg, lib), [], None
    mt = [t for t, _ in moving]
    for t, n, k in trace:
        j = bisect.bisect_right(mt, t) - 1
        if g.is_open and j >= 0 and moving[j][1] and t - moving[j][0] < 0.5:
            g.tier1_moving(t)    # Tier 1 sees a moving track: it holds the gate, as in the pipeline
        e = g.feed(t, n, k)
        if e == "open":
            start = t
        elif e == "close":
            ivs.append((start, t))
    if g.is_open:
        ivs.append((start, trace[-1][0]))
    end = trace[-1][0]
    hit = n = 0
    for a, b in events:
        if a > end:
            continue
        n += 1
        hit += sum(max(0.0, min(b, y) - max(a, x)) for x, y in ivs) >= min(1.0, max(b - a, 0.1))
    return sum(b - a for a, b in ivs) / end, hit, n


def calibrate(job) -> tuple[str, dict, dict]:
    name, path, cache, model, libpath, seconds, cap = job
    from cvkit_detect.motion import GateConfig, load_library
    lib = load_library(libpath)
    fpath, tpath = os.path.join(cache, name + ".frames.json"), os.path.join(cache, name + ".truth.json")
    if not os.path.exists(fpath):
        json.dump(frames(path), open(fpath, "w"))
    if not os.path.exists(tpath):
        json.dump(truth(path, model, seconds), open(tpath, "w"))
    rows, tr = json.load(open(fpath)), json.load(open(tpath))
    trace, period = looped(rows, seconds)
    k = 0
    events, moving = [], []
    while k * period < seconds:          # the loop replays the same people at the same times
        events += [(a + k * period, b + k * period) for a, b in tr["events"]]
        moving += [(t + k * period, m) for t, m in tr["moving"]]
        k += 1
    d0, h0, n0 = simulate(trace, events, moving, GateConfig(), lib)
    base = replace(GateConfig(), floor_ratio=1.5)
    res = {(m, r): simulate(trace, events, moving, replace(base, floor_min_bytes=m, relearn_idle_s=r), lib)
           for m in MARGINS for r in RELEARN}
    ok = [x for x in res if res[x][1] >= 0.95 * h0] if n0 else [x for x in res if x[0] <= cap]
    best = min(ok, key=lambda x: (round(res[x][0], 2), x[1] > 0, x[0])) if ok else (MARGINS[0], 0.0)
    gate = {"floor_ratio": 1.5, "floor_min_bytes": best[0], **({"relearn_idle_s": best[1]} if best[1] else {})}
    d, h, n = res[best]
    return name, gate, {"duty_default": round(d0, 3), "duty": round(d, 3), "events": n, "hit_default": h0, "hit": h}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--demo", required=True, help="the build_feeds.py output")
    ap.add_argument("--model", required=True, help="yolox_tiny.onnx")
    ap.add_argument("--lib", default=None, help="libemd_inspector.so (default: cvkit-detect's search path)")
    ap.add_argument("--seconds", type=float, default=600)
    ap.add_argument("--cap", type=int, default=1000, help="largest floor_min_bytes for a feed with no events")
    ap.add_argument("-j", type=int, default=4)
    a = ap.parse_args()
    meta_path = os.path.join(a.demo, "feeds.json")
    meta = json.load(open(meta_path))
    cache = os.path.join(a.demo, "calib")
    os.makedirs(cache, exist_ok=True)
    jobs = [(m["name"], os.path.join(a.demo, "feeds", m["name"] + ".mp4"), cache, a.model, a.lib, a.seconds, a.cap)
            for m in meta]
    by_name = {m["name"]: m for m in meta}
    d0, d1, h0, h1, n = [], [], 0, 0, 0
    with ProcessPoolExecutor(a.j) as ex:
        for name, gate, r in ex.map(calibrate, jobs):
            by_name[name]["gate"], by_name[name]["gate_calibration"] = gate, r
            d0.append(r["duty_default"]); d1.append(r["duty"]); h0 += r["hit_default"]; h1 += r["hit"]; n += r["events"]
            print(f"{name[:44]:44s} {json.dumps(gate):70s} duty {r['duty_default']:.2f} -> {r['duty']:.2f}  "
                  f"events {r['hit_default']}/{r['events']} -> {r['hit']}/{r['events']}", flush=True)
    json.dump(meta, open(meta_path, "w"), indent=1)
    print(f"gate duty, mean (median): default {st.mean(d0):.2f} ({st.median(d0):.2f}) -> calibrated "
          f"{st.mean(d1):.2f} ({st.median(d1):.2f}); Tier 1 events let through {h0}/{n} -> {h1}/{n}")


if __name__ == "__main__":
    main()
