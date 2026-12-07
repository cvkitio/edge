"""Replay saved event clips through the Hailo detector and compare event rules on identical detections.

For tuning the "is this the same object?" logic: every clip of a camera in a time range is decoded in
time order, run through YOLO on the Hailo (HailoRT InferModel, HEF with on-chip NMS), given track ids by
tracker.IoUTracker (reset at each clip, as a slot hand-over resets hailotracker), and the detections are
fed to several EventTracker configurations side by side. Memory carries across clips, like a running box.

Run on the edge box with the detector stopped (it needs the Hailo):

    sudo systemctl stop cvkit-detect
    sudo PYTHONPATH=~/cvkit-detect python3 ~/cvkit-detect/tools/replay_clips.py \\
        --clips /var/lib/cvkit/clips/home/tapo-parking --from 2026-12-06T13:40 --to 2026-12-06T17:40
    sudo systemctl start cvkit-detect
"""

from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import time

import cv2
import numpy as np

from cvkit_detect.appearance import AppearanceMemory
from cvkit_detect.bench import letterbox
from cvkit_detect.detectors import RawDetection
from cvkit_detect.detectors.coco import COCO80
from cvkit_detect.events import EventPolicy, EventTracker
from cvkit_detect.geometry import letterbox_geometry, unletterbox
from cvkit_detect.tracker import IoUTracker


def parse_nms_by_class(buf: np.ndarray, score_thr: float) -> list[RawDetection]:
    """HAILO NMS BY CLASS (float32): per class, a count then count x (ymin, xmin, ymax, xmax, score)."""
    out, i = [], 0
    for c in range(len(COCO80)):
        if i >= len(buf):
            break
        n = int(buf[i]); i += 1
        for _ in range(n):
            y0, x0, y1, x1, s = buf[i:i + 5]; i += 5
            if s >= score_thr:
                out.append(RawDetection(COCO80[c], float(s), (float(x0), float(y0), float(x1), float(y1))))
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--clips", required=True)
    ap.add_argument("--from", dest="t_from", required=True, help="UTC, e.g. 2026-12-06T13:40")
    ap.add_argument("--to", dest="t_to", required=True)
    ap.add_argument("--hef", default="/usr/share/hailo-models/yolov8s_h8l.hef")
    ap.add_argument("--fps", type=float, default=10.0)
    ap.add_argument("--json")
    a = ap.parse_args()
    from hailo_platform import FormatType, HailoSchedulingAlgorithm, VDevice

    utc = dt.timezone.utc
    t0 = dt.datetime.fromisoformat(a.t_from).replace(tzinfo=utc).timestamp()
    t1 = dt.datetime.fromisoformat(a.t_to).replace(tzinfo=utc).timestamp()
    metas = []
    for f in sorted(glob.glob(os.path.join(a.clips, "*.json"))):
        m = json.load(open(f))
        if t0 <= m["start"] <= t1 and os.path.exists(f[:-5] + ".mp4"):
            metas.append((m, f[:-5] + ".mp4"))
    print(f"{len(metas)} clips")

    cur = {"rgb": None, "size": None}

    def crop(bbox):
        px, py, cw, ch = letterbox_geometry(cur["size"], (640, 640))
        x0, y0, x1, y1 = bbox
        return cur["rgb"][int(py + y0 * ch):int(py + y1 * ch) + 1, int(px + x0 * cw):int(px + x1 * cw) + 1]

    configs = {
        "old": EventTracker(EventPolicy(repeat_overlap=0, repeat_recheck=False, appearance_ssim=0)),
        "geometry": EventTracker(EventPolicy(appearance_ssim=0)),
        "geometry+appearance": EventTracker(EventPolicy()),
    }
    configs["geometry+appearance"].appearance = AppearanceMemory(crop)
    events = {k: [] for k in configs}
    notes = []
    configs["geometry+appearance"].on_note = lambda now, tid, label, outcome: notes.append(
        (dt.datetime.fromtimestamp(now, dt.timezone(dt.timedelta(hours=11))).strftime("%H:%M:%S"), tid, label, outcome))
    params = VDevice.create_params()
    params.scheduling_algorithm = HailoSchedulingAlgorithm.ROUND_ROBIN
    with VDevice(params) as vd:
        im = vd.create_infer_model(a.hef)
        im.set_batch_size(1)
        for o in im.outputs:
            o.set_format_type(FormatType.FLOAT32)
        cm = im.configure()
        b = cm.create_bindings()
        out_name = im.outputs[0].name
        outbuf = np.empty(im.outputs[0].shape, dtype=np.float32)
        b.output(out_name).set_buffer(outbuf)
        inp_name = im.inputs[0].name
        frames = 0
        tstart = time.time()
        for m, path in metas:
            cap = cv2.VideoCapture(path)
            vfps = cap.get(cv2.CAP_PROP_FPS) or 15.0
            step = max(1, round(vfps / a.fps))
            tracker = IoUTracker()
            n = 0
            while True:
                ok, bgr = cap.read()
                if not ok:
                    break
                if n % step:
                    n += 1
                    continue
                now = m["start"] + n / vfps
                n += 1
                size = (bgr.shape[1], bgr.shape[0])
                rgb = letterbox(bgr, (640, 640))
                cur["rgb"], cur["size"] = rgb, size
                b.input(inp_name).set_buffer(np.ascontiguousarray(rgb))
                cm.run([b], 10000)
                raw = parse_nms_by_class(outbuf, 0.3)
                dets = [type(d)(d.track_id, d.label, d.confidence, unletterbox(d.bbox, size))
                        for d in tracker.update(raw)]
                for k, tr in configs.items():
                    for e in tr.update(now, dets):
                        if e.kind == "start":
                            events[k].append({"t": now, "label": e.label, "bbox": [round(v, 3) for v in e.bbox]})
                frames += 1
            for tr in configs.values():      # the gate closes between clips
                tr.update(m["end"] + 10, [])
        dur = time.time() - tstart
        res = {"clips": len(metas), "frames": frames, "seconds": round(dur, 1),
               "events": {k: len(v) for k, v in events.items()}, "detail": events}
        print(json.dumps({k: res[k] for k in ("clips", "frames", "seconds", "events")}, indent=1), flush=True)
        res["notes"] = notes
        import collections
        print("decisions (geometry+appearance):", collections.Counter(n[3].split(":")[0][:60] for n in notes).most_common(12), flush=True)
        for n in notes:
            if n[3] == "event" or "appearance" in n[3] or "checked again" in n[3] or "moved away" in n[3]:
                print("  ", n, flush=True)
        for k, v in events.items():
            print(k, [(dt.datetime.fromtimestamp(e["t"], dt.timezone(dt.timedelta(hours=11))).strftime("%H:%M:%S"),
                       e["label"], e["bbox"]) for e in v][:80], flush=True)
        if a.json:
            with open(a.json, "w") as f:
                json.dump(res, f)
        os._exit(0)   # HailoRT 4.23 teardown crashes on the Pi; exit without releasing


if __name__ == "__main__":
    main()
