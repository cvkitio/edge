"""Replay saved clips through the motion-vector scorer (motionvectors.MVField) and draw what it sees.

For each clip: decode with PyAV (+export_mvs), feed the vectors into MVField exactly as the live probe
does, classify every cell once a second, and (with --events) score the box of every event that falls
in the clip. With --draw, writes one overlay image per clip at its busiest second: travel cells green,
sway amber, jitter grey, with an arrow per cell for the net movement over the window.

    python3 tools/mv_replay.py --clips /var/lib/cvkit/clips/home/tapo-parking --events events.json \\
        --draw out/ --json mv.json

events.json is a list of cvkit.detect.v1 events (e.g. pulled from the hub's DETECT stream).
"""

from __future__ import annotations

import argparse
import glob
import json
import os
from datetime import datetime

import av
import cv2
import numpy as np

from cvkit_detect.motionvectors import MVConfig, MVField

COL = {"travel": (80, 200, 60), "sway": (0, 170, 255), "jitter": (150, 150, 150)}


def draw(img: np.ndarray, f: MVField, c: dict, boxes=()) -> np.ndarray:
    out = img.copy()
    h, w = out.shape[:2]
    cw, ch = w / f.gw, h / f.gh
    v, _ = f._sums(-1e18)
    over = out.copy()
    for k in ("jitter", "sway", "travel"):
        for gy, gx in zip(*np.nonzero(c[k])):
            p0 = (int(gx * cw), int(gy * ch))
            cv2.rectangle(over, p0, (int((gx + 1) * cw), int((gy + 1) * ch)), COL[k], -1)
    out = cv2.addWeighted(over, 0.35, out, 0.65, 0)
    for gy, gx in zip(*np.nonzero(c["active"])):
        cx, cy = int((gx + 0.5) * cw), int((gy + 0.5) * ch)
        dx, dy = v[gy, gx]
        n = np.hypot(dx, dy)
        if n > 0:
            L = min(cw * 0.9, 4 + n * 0.5)
            cv2.arrowedLine(out, (cx, cy), (int(cx + dx / n * L), int(cy + dy / n * L)), (255, 255, 255), 1,
                            tipLength=0.35)
    for b, label in boxes:
        cv2.rectangle(out, (int(b[0] * w), int(b[1] * h)), (int(b[2] * w), int(b[3] * h)), (255, 0, 200), 2)
        cv2.putText(out, label, (int(b[0] * w), max(14, int(b[1] * h) - 5)), cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                    (255, 0, 200), 2)
    return out


def replay(path: str, start: float, cfg: MVConfig, events: list, draw_dir: str | None, name: str) -> dict:
    res = {"clip": os.path.basename(path), "ticks": [], "events": []}
    best = None
    with av.open(path) as c:
        st = c.streams.video[0]
        st.codec_context.options = {"flags2": "+export_mvs"}
        f = None
        t0 = None
        last = None
        for fr in c.decode(st):
            if fr.pts is None:
                continue
            t0 = fr.pts if t0 is None else t0
            t = start + float((fr.pts - t0) * st.time_base)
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
            for e in events:
                # as live: scored when it starts, then once a second for a while; the best is kept
                if e["_t"] <= t <= e["_t"] + 6 and t - e.get("_last", -1e18) >= 1.0:
                    e["_last"] = t
                    sc = f.score_box(e["bbox"])
                    if "start" not in e:
                        e["start"] = sc
                        res["events"].append(e)
                    if sc and sc["active"] and sc["eff"] >= (e.get("best") or {}).get("eff", -1):
                        e["best"] = sc
            if last is None or t - last >= 1.0:
                last = t
                cl = f.classes()
                if cl is None:
                    continue
                f.learn(cl)
                s = f.summary(cl)
                s["t"] = round(t, 2)
                res["ticks"].append(s)
                score = s["travel"] * 3 + s["sway"] + s["jitter"]
                if draw_dir and (best is None or score > best[0]):
                    boxes = [(e["bbox"], e["label"]) for e in events if abs(e["_t"] - t) < 4]
                    best = (score, draw(fr.to_ndarray(format="bgr24"), f, cl, boxes), s)
    if best is not None:
        cv2.imwrite(os.path.join(draw_dir, f"{name}.jpg"), best[1], [cv2.IMWRITE_JPEG_QUALITY, 85])
        res["drawn"] = best[2]
    if f is not None:
        res["sway_frac"] = round(f.sway_frac, 3)
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--clips", required=True, help="a camera's clip folder (.mp4 + .json)")
    ap.add_argument("--events", help="events JSON list")
    ap.add_argument("--draw", help="folder for overlay images")
    ap.add_argument("--json")
    ap.add_argument("--long-s", type=float, default=MVConfig.long_s)
    a = ap.parse_args()
    cfg = MVConfig(long_s=a.long_s)
    evs = []
    if a.events:
        for e in json.load(open(a.events)):
            e["_t"] = datetime.fromisoformat(e["first_seen"]).timestamp()
            evs.append(e)
    if a.draw:
        os.makedirs(a.draw, exist_ok=True)
    cam = os.path.basename(a.clips.rstrip("/"))
    out = []
    for meta in sorted(glob.glob(os.path.join(a.clips, "*.json"))):
        m = json.load(open(meta))
        mp4 = meta[:-5] + ".mp4"
        if not os.path.exists(mp4):
            continue
        mine = [e for e in evs if e.get("camera") == cam and m["start"] - 1 <= e["_t"] <= m["end"] + 1]
        r = replay(mp4, m["start"], cfg, mine, a.draw, os.path.basename(meta)[:-5])
        out.append(r)
        r["events"] = [{"label": e["label"], "t": e["_t"], "bbox": e["bbox"], "start": e["start"],
                        "best": e.get("best")} for e in r["events"]]
        for e in r["events"]:
            print(cam, datetime.fromtimestamp(e["t"]).strftime("%m-%d %H:%M:%S"), e["label"], "start", e["start"],
                  "best", e["best"])
    if a.json:
        json.dump(out, open(a.json, "w"))


if __name__ == "__main__":
    main()
