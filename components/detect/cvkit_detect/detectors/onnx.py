"""ONNX Runtime detector: one model file, whichever accelerator the machine has.

Provider choice ("auto"): TensorRT > CUDA > CoreML > DirectML > OpenVINO > ROCm > CPU, taking the
first that this onnxruntime build offers. Install the build that matches the machine:
`onnxruntime` (CPU; on macOS it includes CoreML), `onnxruntime-gpu` (CUDA/TensorRT),
`onnxruntime-directml` (Windows), `onnxruntime-openvino` (Intel).

Input conventions differ by model family and are handled here:
  yolox   BGR, 0-255 float, NCHW (as the official YOLOX demo feeds it)
  yolov8  RGB, 0-1 float, NCHW (Ultralytics export)
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from pathlib import Path

import numpy as np

from ..concurrency import INFER
from . import RawDetection
from .coco import COCO80
from .postprocess import decode_yolov8, decode_yolox, nms

log = logging.getLogger(__name__)

PREFERENCE = ("TensorrtExecutionProvider", "CUDAExecutionProvider", "CoreMLExecutionProvider",
              "DmlExecutionProvider", "OpenVINOExecutionProvider", "ROCMExecutionProvider",
              "CPUExecutionProvider")
FORMATS = ("yolox", "yolov8")


def choose_providers(requested: list[str] | tuple[str, ...], available: list[str]) -> list[str]:
    """Resolve the configured provider list against what this onnxruntime build has; CPU is always last."""
    want = list(requested) or ["auto"]
    if want == ["auto"]:
        out = [p for p in PREFERENCE if p in available]
    else:
        out = []
        for p in want:
            name = p if p.endswith("ExecutionProvider") else f"{p}ExecutionProvider"
            name = {"CudaExecutionProvider": "CUDAExecutionProvider", "CoremlExecutionProvider":
                    "CoreMLExecutionProvider", "OpenvinoExecutionProvider": "OpenVINOExecutionProvider",
                    "DirectmlExecutionProvider": "DmlExecutionProvider", "CpuExecutionProvider":
                    "CPUExecutionProvider", "TensorrtExecutionProvider": "TensorrtExecutionProvider"}.get(name, name)
            if name in available:
                out.append(name)
            else:
                log.warning("onnxruntime provider %s not available here (have %s)", name, available)
    if "CPUExecutionProvider" not in out:
        out.append("CPUExecutionProvider")
    return out


def usable_cpus(cpu_max: str = "/sys/fs/cgroup/cpu.max", cfs_quota: str = "/sys/fs/cgroup/cpu/cpu.cfs_quota_us",
                cfs_period: str = "/sys/fs/cgroup/cpu/cpu.cfs_period_us") -> int:
    """CPUs this process may actually use: its CPU affinity, capped by a container's CPU quota (cgroup v2 cpu.max,
    or v1 cfs_quota/period), rounded up. ONNX Runtime sizes its pool from the host's cores instead, so under
    `docker run --cpus 2` on a 16-core host it starts 16 threads that the quota then throttles (2.6x slower)."""
    try:
        n = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):      # macOS, Windows
        n = os.cpu_count() or 1
    quota = period = None
    try:
        q, per = Path(cpu_max).read_text().split()[:2]
        if q != "max":
            quota, period = int(q), int(per)
    except (OSError, ValueError):
        try:
            q = int(Path(cfs_quota).read_text())
            if q > 0:
                quota, period = q, int(Path(cfs_period).read_text())
        except (OSError, ValueError):
            pass
    if quota and period and period > 0:
        n = min(n, max(1, math.ceil(quota / period)))
    return max(1, n)


class OnnxDetector:
    def __init__(self, model: str, format: str = "yolox", providers=("auto",), score_threshold: float = 0.3,
                 iou_threshold: float = 0.45, labels: tuple[str, ...] = COCO80, threads: int = 0):
        import onnxruntime as ort
        if format not in FORMATS:
            raise ValueError(f"model.format must be one of {FORMATS}, not {format!r}")
        self.format, self.labels = format, labels
        self.score_threshold, self.iou_threshold = score_threshold, iou_threshold
        so = ort.SessionOptions()
        if not threads:
            usable = usable_cpus()
            if usable < (os.cpu_count() or usable):   # limited by a quota or affinity: size the pool to fit
                threads = usable
        if threads:
            so.intra_op_num_threads = threads
        self.threads = threads or 0   # 0: ONNX Runtime's own default (every core)
        # Idle pool threads sleep instead of spinning. run() is serialised and the camera pipelines share the CPU,
        # so a spinning pool only burns the cores (and a container's CPU quota) the decoders need.
        so.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self.providers = choose_providers(list(providers), ort.get_available_providers())
        self.session = ort.InferenceSession(model, sess_options=so, providers=self.providers)
        inp = self.session.get_inputs()[0]
        self.input_name = inp.name
        h, w = inp.shape[2], inp.shape[3]
        if not isinstance(h, int) or not isinstance(w, int):
            h = w = 640   # dynamic-shape export
        self.input_size = (w, h)
        self.name = f"onnx:{model.rsplit('/', 1)[-1]}@{self.session.get_providers()[0].replace('ExecutionProvider', '')}"
        self._lock = threading.Lock()   # some providers (CoreML, DirectML) don't like concurrent run()
        log.info("detector %s, providers %s, input %dx%d, threads %s", self.name, self.session.get_providers(), w, h,
                 self.threads or "default")

    def _prep(self, rgb: np.ndarray) -> np.ndarray:
        if self.format == "yolox":
            x = rgb[:, :, ::-1].astype(np.float32)          # BGR, 0-255
        else:
            x = rgb.astype(np.float32) / 255.0               # RGB, 0-1
        return np.ascontiguousarray(x.transpose(2, 0, 1)[None])

    def detect(self, rgb: np.ndarray) -> list[RawDetection]:
        w, h = self.input_size
        if rgb.shape[:2] != (h, w):
            raise ValueError(f"frame is {rgb.shape[1]}x{rgb.shape[0]}, detector wants {w}x{h}")
        x = self._prep(rgb)
        INFER.start()
        t0 = time.perf_counter()
        with self._lock:
            t1 = time.perf_counter()
            try:
                out = self.session.run(None, {self.input_name: x})[0]
            finally:
                INFER.record(t1 - t0, time.perf_counter() - t1)   # waited for the model, then ran
        dec = decode_yolox if self.format == "yolox" else decode_yolov8
        boxes, scores, cls = dec(out, w, h, self.score_threshold)
        keep = nms(boxes, scores, cls, self.iou_threshold)
        return [RawDetection(self.labels[int(cls[i])] if int(cls[i]) < len(self.labels) else str(int(cls[i])),
                             float(scores[i]), tuple(float(v) for v in boxes[i])) for i in keep]
