"""How many cameras can this machine detect for? Runs a detector backend on frames and reports fps.

Needs only numpy, opencv and the backend's runtime (no GStreamer, no NATS), so anyone trialling cvkit
on a laptop, Mac, PC or NAS can run it before installing anything else:

    python -m cvkit_detect.bench --model yolox_s.onnx [--video clip.mp4] [--providers auto] [-n 200]

Cameras supported = fps / (camera fps x gate duty). It prints that for 17% duty (an indoor camera tuned
on our test site) and 50% (busy or outdoor scenes), at 10 fps per camera.

``--concurrency 1,2,4,8`` also runs that many cameras at once against the one shared model, as the edge
does, and reports runs/s, inference time and how long frames wait for the model at each level: the point
where runs/s stops rising and the wait climbs is this machine's concurrent-detection limit.
"""

from __future__ import annotations

import argparse
import json
import platform
import statistics
import time

import numpy as np


def letterbox(bgr: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    """Centre letterbox to size (w, h), as GStreamer's videoscale does in the pipeline; returns RGB."""
    import cv2
    w, h = size
    sh, sw = bgr.shape[:2]
    s = min(w / sw, h / sh)
    nw, nh = round(sw * s), round(sh * s)
    out = np.full((h, w, 3), 0, np.uint8)
    x, y = (w - nw) // 2, (h - nh) // 2
    out[y:y + nh, x:x + nw] = cv2.resize(bgr, (nw, nh), interpolation=cv2.INTER_LINEAR)
    return out[:, :, ::-1].copy()


def frames(video: str | None, size: tuple[int, int], n: int):
    if not video:
        rng = np.random.default_rng(0)
        f = rng.integers(0, 255, (size[1], size[0], 3), dtype=np.uint8)
        for _ in range(n):
            yield f
        return
    import cv2
    cap = cv2.VideoCapture(video)
    got = 0
    while got < n:
        ok, bgr = cap.read()
        if not ok:
            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ok, bgr = cap.read()
            if not ok:
                raise SystemExit(f"can't read {video}")
        yield letterbox(bgr, size)
        got += 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--backend", default="onnx")
    ap.add_argument("--model", required=True, help=".onnx file (YOLOX or YOLOv8/11)")
    ap.add_argument("--format", default="yolox", choices=("yolox", "yolov8"))
    ap.add_argument("--providers", default="auto", help="comma list, e.g. CoreML,CPU or CUDA")
    ap.add_argument("--threads", type=int, default=0)
    ap.add_argument("--video", help="a video file to take frames from (default: random frames)")
    ap.add_argument("-n", type=int, default=200)
    ap.add_argument("--json", help="write the result here")
    ap.add_argument("--concurrency", help="comma list of concurrent cameras to try, e.g. 1,2,4,8")
    ap.add_argument("--seconds", type=float, default=5.0, help="per concurrency level")
    a = ap.parse_args(argv)

    from .detectors import make_detector
    det = make_detector(a.backend, model=a.model, format=a.format, providers=a.providers.split(","),
                        threads=a.threads)
    fr = list(frames(a.video, det.input_size, min(a.n, 50)))
    for f in fr[:10]:                       # warm up (provider compile, caches)
        det.detect(f)
    ts, found = [], 0
    for i in range(a.n):
        t = time.perf_counter()
        found += len(det.detect(fr[i % len(fr)]))
        ts.append(time.perf_counter() - t)
    fps = 1 / statistics.mean(ts)
    res = {"detector": det.name, "input": f"{det.input_size[0]}x{det.input_size[1]}",
           "machine": f"{platform.system()} {platform.machine()} {platform.processor() or ''}".strip(),
           "frames": a.n, "fps": round(fps, 1), "ms_p50": round(1000 * statistics.median(ts), 1),
           "ms_p90": round(1000 * sorted(ts)[int(0.9 * (len(ts) - 1))], 1),
           "detections_per_frame": round(found / a.n, 2),
           "cameras_at_17pct_duty": int(fps / (10 * 0.17)), "cameras_at_50pct_duty": int(fps / (10 * 0.5))}
    if a.concurrency:
        res["concurrency"] = [sweep(det, fr, int(n), a.seconds) for n in a.concurrency.split(",")]
    print(json.dumps(res, indent=1))
    if a.json:
        json.dump(res, open(a.json, "w"), indent=1)
    return 0


def sweep(det, fr: list, n: int, seconds: float) -> dict:
    """n cameras sending frames to the shared detector at once for ``seconds``: what the model then delivers."""
    import threading

    from . import concurrency
    stop = time.monotonic() + seconds
    concurrency.INFER.take()

    def cam(i: int) -> None:
        k = i
        while time.monotonic() < stop:
            det.detect(fr[k % len(fr)])
            k += 1
    ts = [threading.Thread(target=cam, args=(i,)) for i in range(n)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    w = concurrency.INFER.take()
    return {"cameras_at_once": n, **{k: w[k] for k in ("runs_per_s", "infer_ms", "infer_p95_ms", "wait_ms",
                                                       "wait_p95_ms", "model_busy")}}


if __name__ == "__main__":
    raise SystemExit(main())
