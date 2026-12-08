"""Tier 1 detector backends.

cvkit runs the same pipeline on very different hardware, so the detector is pluggable:

  hailo   hailonet + hailotracker inside the GStreamer pipeline (Raspberry Pi 5 + AI HAT). The default, and
          the only backend that needs the Hailo packages; nothing here imports them.
  onnx    ONNX Runtime on whatever the machine has: CoreML (Apple Neural Engine / GPU on a Mac), CUDA or
          TensorRT (NVIDIA), DirectML (any Windows GPU), OpenVINO (Intel CPU/iGPU/NPU) or plain CPU. One
          Apache-2.0 YOLOX (or a YOLOv8/11 export) .onnx file runs everywhere; frames come out of the
          pipeline through an appsink and boxes get track ids from tracker.IoUTracker.

Every backend returns RawDetection boxes normalised to the network input, so geometry.unletterbox and
the event logic downstream don't care which one ran.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import numpy as np

BACKENDS = ("hailo", "onnx")


@dataclass(frozen=True)
class RawDetection:
    label: str
    confidence: float
    box: tuple[float, float, float, float]   # normalised x0, y0, x1, y1 on the network input


class Detector(Protocol):
    name: str
    input_size: tuple[int, int]               # (width, height) the frames must be letterboxed to

    def detect(self, rgb: np.ndarray) -> list[RawDetection]:
        """rgb: (H, W, 3) uint8, already letterboxed to input_size."""
        ...


def make_detector(backend: str, **kw) -> Detector | None:
    """The in-process detector for a backend, or None for hailo (which runs inside GStreamer)."""
    if backend == "hailo":
        return None
    if backend == "onnx":
        from .onnx import OnnxDetector
        return OnnxDetector(**kw)
    raise ValueError(f"model.backend must be one of {BACKENDS}, not {backend!r}")
