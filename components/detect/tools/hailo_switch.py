"""Measure the Hailo model-switch cost: the same inferences run alone, then interleaved with a second model.

With the HailoRT scheduler, two models configured on one VDevice time-share the chip; every hand-over loads the
other network's weights and config over PCIe. Switch cost per hand-over is estimated as

    (time per inference when interleaved 1:1) - (mean of each model's time per inference alone)

and, for cascade-shaped loads, as the throughput lost when model B runs once every N frames of model A.

Run on the edge box with nothing else using the Hailo (stop cvkit-detect first):

    sudo systemctl stop cvkit-detect
    python3 tools/hailo_switch.py /usr/share/hailo-models/yolov6n_h8l.hef /usr/share/hailo-models/scrfd_2.5g_h8l.hef
    sudo systemctl start cvkit-detect
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import time

import numpy as np
from hailo_platform import FormatType, HailoSchedulingAlgorithm, VDevice


def setup(vd, path):
    im = vd.create_infer_model(path)
    im.set_batch_size(1)
    for o in im.outputs:
        o.set_format_type(FormatType.FLOAT32)
    cm = im.configure()
    cm.set_scheduler_timeout(0)
    cm.set_scheduler_threshold(1)
    b = cm.create_bindings()
    for i in im.inputs:
        b.input(i.name).set_buffer(np.random.randint(0, 255, i.shape, dtype=np.uint8))
    for o in im.outputs:
        b.output(o.name).set_buffer(np.empty(o.shape, dtype=np.float32))
    return im, cm, b


def run(cm, b, n):
    ts = []
    for _ in range(n):
        t = time.perf_counter()
        cm.run([b], 10000)
        ts.append(time.perf_counter() - t)
    return ts


def ms(ts):
    return {"mean_ms": round(1000 * statistics.mean(ts), 3), "p50_ms": round(1000 * statistics.median(ts), 3),
            "p90_ms": round(1000 * sorted(ts)[int(0.9 * (len(ts) - 1))], 3), "n": len(ts)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("hef_a")
    ap.add_argument("hef_b")
    ap.add_argument("-n", type=int, default=300)
    ap.add_argument("--json")
    a = ap.parse_args()
    p = VDevice.create_params()
    p.scheduling_algorithm = HailoSchedulingAlgorithm.ROUND_ROBIN
    out = {"a": a.hef_a, "b": a.hef_b}
    with VDevice(p) as vd:
        ima, cma, ba = setup(vd, a.hef_a)
        imb, cmb, bb = setup(vd, a.hef_b)
        run(cma, ba, 30)
        run(cmb, bb, 30)                                  # warm both
        alone_a = run(cma, ba, a.n)
        alone_b = run(cmb, bb, a.n)
        out["alone_a"], out["alone_b"] = ms(alone_a), ms(alone_b)
        inter_a, inter_b = [], []
        for _ in range(a.n):                              # strict 1:1 alternation: a switch before every inference
            inter_a += run(cma, ba, 1)
            inter_b += run(cmb, bb, 1)
        out["interleaved_a"], out["interleaved_b"] = ms(inter_a), ms(inter_b)
        sw_a = statistics.median(inter_a) - statistics.median(alone_a)
        sw_b = statistics.median(inter_b) - statistics.median(alone_b)
        out["switch_ms_to_a"], out["switch_ms_to_b"] = round(1000 * sw_a, 3), round(1000 * sw_b, 3)
        bursts = {}
        for every in (5, 10, 25):                         # cascade shape: B once every N frames of A
            t = time.perf_counter()
            na = 0
            for _ in range(max(1, a.n // every)):
                run(cma, ba, every)
                run(cmb, bb, 1)
                na += every
            dt = time.perf_counter() - t
            ideal = na * statistics.mean(alone_a) + (na // every) * statistics.mean(alone_b)
            bursts[every] = {"a_fps": round(na / dt, 1), "overhead_pct": round(100 * (dt - ideal) / dt, 1)}
        out["bursts"] = bursts
        # Report before tearing down: releasing configured models crashes HailoRT 4.23 on the Pi (the same
        # teardown bug cvkit-detect avoids), so exit straight after writing, like the service does.
        print(json.dumps(out, indent=1), flush=True)
        if a.json:
            with open(a.json, "w") as f:
                json.dump(out, f, indent=1)
        os._exit(0)


if __name__ == "__main__":
    main()
