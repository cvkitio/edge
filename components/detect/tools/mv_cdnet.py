"""Score the motion-vector classifier (motionvectors.MVField) against CDnet 2014's pixel ground truth.

CDnet 2014 (changedetection.net, Wang et al. CVPRW 2014) has 53 sequences in 11 categories with a
hand-labelled motion mask per frame. That includes the cases that break a motion gate: trees and water
(dynamicBackground), camera shake (cameraJitter), headlights (nightVideos), thermal, snow and rain
(badWeather), heat haze (turbulence) and PTZ. Research use only; frames aren't redistributed.

Each sequence is encoded the way a camera does it (H.264, no B-frames, 1 s GOP, ffmpeg in this test tool
only). Its motion vectors are fed through MVField frame by frame. Every 5th frame inside the sequence's
temporal ROI is then compared with the ground truth on the same grid:

- a grid cell is truly moving when at least 10% of its in-ROI pixels are labelled motion (255)
- frame level: does the frame contain real motion (any moving cell), and did MVField report it?
    travel: at least --blob connected travel cells        (the new score)
    active: at least --blob connected active cells        (motion vectors by size alone, the baseline)
- cell level: the share of travel (or active) cells that sit on or next to real motion

    python3 tools/mv_cdnet.py --cdnet /srv/data/cvkit/datasets/cdnet2014 --out cdnet-mv.json
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import subprocess
import tempfile
from collections import defaultdict

import av
import cv2
import numpy as np

from cvkit_detect.motionvectors import MVConfig, MVField


def encode(frames_dir: str, out: str, fps: int) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-framerate", str(fps), "-i", os.path.join(frames_dir, "in%06d.jpg"),
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-bf", "0", "-g", str(fps),
                    "-pix_fmt", "yuv420p", out], check=True)


def truth_cells(gt: np.ndarray, gw: int, gh: int, min_frac: float):
    h, w = gt.shape
    roi = gt != 85
    fg = gt == 255
    cell = np.zeros((gh, gw), bool)
    known = np.zeros((gh, gw), bool)
    for gy in range(gh):
        y0, y1 = gy * h // gh, (gy + 1) * h // gh
        for gx in range(gw):
            x0, x1 = gx * w // gw, (gx + 1) * w // gw
            r = roi[y0:y1, x0:x1].sum()
            if r:
                known[gy, gx] = True
                cell[gy, gx] = fg[y0:y1, x0:x1].sum() >= min_frac * r
    return cell, known


def largest(mask: np.ndarray) -> int:
    return MVField.largest_blob(mask)


def run_sequence(seq: str, cfg: MVConfig, fps: int, blob: int, tmp: str) -> dict:
    lo, hi = (int(x) for x in open(os.path.join(seq, "temporalROI.txt")).read().split()[:2])
    mp4 = os.path.join(tmp, "seq.mp4")
    encode(os.path.join(seq, "input"), mp4, fps)
    r = {"frames": 0, "truth": 0, "travel_tp": 0, "travel_fp": 0, "active_tp": 0, "active_fp": 0,
         "travel_cells": 0, "travel_on": 0, "active_cells": 0, "active_on": 0, "rows": []}
    busy = None
    with av.open(mp4) as c:
        st = c.streams.video[0]
        st.codec_context.options = {"flags2": "+export_mvs"}
        f = None
        for i, fr in enumerate(c.decode(st), start=1):
            t = i / fps
            if f is None:
                f = MVField(cfg, fr.width, fr.height)
            sd = fr.side_data.get("MOTION_VECTORS")
            if sd is not None:
                a = sd.to_ndarray()
                a = a[a["source"] < 0]
                s = np.maximum(a["motion_scale"].astype(np.float32), 1.0)
                f.add(t, a["dst_x"], a["dst_y"], a["motion_x"] / s, a["motion_y"] / s,
                      a["w"].astype(np.float32) * a["h"] / 256.0)
            else:
                f.add(t, np.zeros(0), np.zeros(0), np.zeros(0), np.zeros(0))
            if i < lo or i > hi or i % 5:
                continue
            cl = f.classes()
            gtp = os.path.join(seq, "groundtruth", f"gt{i:06d}.png")
            if cl is None or not os.path.exists(gtp):
                continue
            f.learn(cl)
            # learned "always busy" cells (water, foliage, a fountain): active most of the time
            busy = cl["active"].astype(np.float32) if busy is None else 0.95 * busy + 0.05 * cl["active"]
            gt = cv2.imread(gtp, cv2.IMREAD_GRAYSCALE)
            truth, known = truth_cells(gt, f.gw, f.gh, 0.10)
            near = cv2.dilate(truth.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool)
            real = bool(truth.any())
            travel = cl["travel"] & known
            active = cl["active"] & known
            masked = travel & (busy < 0.5)
            r["rows"].append([int(real), largest(active), largest(travel), largest(masked)])
            r["frames"] += 1
            r["truth"] += real
            for k, m in (("travel", travel), ("active", active)):
                hit = largest(m) >= blob
                r[f"{k}_tp" if real else f"{k}_fp"] += hit
                r[f"{k}_cells"] += int(m.sum())
                r[f"{k}_on"] += int((m & near).sum())
        r["sway_frac"] = round(f.sway_frac, 3) if f else None
    return r


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdnet", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--fps", type=int, default=25)
    ap.add_argument("--blob", type=int, default=2)
    ap.add_argument("--only", default="", help="comma-separated categories")
    a = ap.parse_args()
    cfg = MVConfig()
    res = {}
    seqs = sorted(glob.glob(os.path.join(a.cdnet, "frames", "*", "*", "temporalROI.txt")))
    with tempfile.TemporaryDirectory() as tmp:
        for p in seqs:
            seq = os.path.dirname(p)
            cat, name = seq.split(os.sep)[-2:]
            if a.only and cat not in a.only.split(","):
                continue
            try:
                res[f"{cat}/{name}"] = run_sequence(seq, cfg, a.fps, a.blob, tmp)
            except Exception as ex:  # noqa: BLE001
                res[f"{cat}/{name}"] = {"error": str(ex)}
            print(cat, name, res[f"{cat}/{name}"], flush=True)
            json.dump(res, open(a.out, "w"), indent=1)
    agg = defaultdict(lambda: defaultdict(int))  # noqa
    for k, r in res.items():
        if "error" in r:
            continue
        for kk, v in r.items():
            if isinstance(v, int):
                agg[k.split("/")[0]][kk] += v
        agg[k.split("/")[0]].setdefault("rows", []).extend(r["rows"])
    print(f"\n{'category':26s} frames real%  travel TPR  FPR  on-target | active TPR  FPR  on-target")
    for cat, r in sorted(agg.items()):
        P, N = max(r["truth"], 1), max(r["frames"] - r["truth"], 1)
        print(f"{cat:26s} {r['frames']:6d} {100 * r['truth'] / max(r['frames'], 1):4.0f}%  "
              f"{r['travel_tp'] / P:9.2f} {r['travel_fp'] / N:4.2f} {r['travel_on'] / max(r['travel_cells'], 1):9.2f} | "
              f"{r['active_tp'] / P:9.2f} {r['active_fp'] / N:4.2f} {r['active_on'] / max(r['active_cells'], 1):9.2f}")
    # threshold sweep on the largest blob: for each signal, the blob size that keeps 90% of real-motion
    # frames, and the share of no-motion frames it still flags
    print(f"\n{'category':26s} {'signal':8s} blob@90%TPR  FPR there")
    for cat, r in sorted(agg.items()):
        rows = np.array(r["rows"]) if r["rows"] else np.zeros((0, 4))
        pos, neg = rows[rows[:, 0] == 1], rows[rows[:, 0] == 0]
        for j, name in ((1, "active"), (2, "travel"), (3, "masked")):
            if not len(pos):
                continue
            b = max(1, int(np.quantile(pos[:, j], 0.10)))
            fpr = float((neg[:, j] >= b).mean()) if len(neg) else float("nan")
            print(f"{cat:26s} {name:8s} {b:11d}  {fpr:9.2f}")


if __name__ == "__main__":
    main()
