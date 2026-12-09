"""Blow up a detection box for a closer look: crop to the box, then 4x super-resolution.

The model is Real-ESRGAN's compact general model (realesr-general-x4v3, BSD-3-Clause), exported to ONNX at image
build time (tools/export_sr.py) and run on the CPU with onnxruntime: ~1 s for a 160 px crop on nas01. Super-resolution
makes a small crop easier to look at but it invents plausible detail; it is for looking, not evidence. Without the
model (dev machines) it falls back to a Lanczos resize, and says so.
"""

from __future__ import annotations

import io
import logging
import os
import threading

from PIL import Image

log = logging.getLogger(__name__)

MODEL = os.environ.get("CVKIT_SR_MODEL", "/opt/cvkit/sr-x4.onnx")
MAX_IN = 192            # longest side of the crop fed to the model (cost grows with area)
MAX_IN_FRAME = 320      # a region someone picked from a paused video frame: more detail is the point (~3x the cost)
_sess = None
_lock = threading.Lock()


def _session():
    global _sess
    if _sess is None and os.path.exists(MODEL):
        import onnxruntime as ort
        o = ort.SessionOptions()
        o.intra_op_num_threads = 2
        _sess = ort.InferenceSession(MODEL, o, providers=["CPUExecutionProvider"])
    return _sess


def box_crop(im: Image.Image, bbox: list[float], pad: float = 0.35) -> Image.Image:
    """The box plus ``pad`` of its size on each side, clamped to the frame."""
    w, h = im.size
    x0, y0, x1, y1 = bbox
    bw, bh = (x1 - x0) * w, (y1 - y0) * h
    l, t = max(0, int(x0 * w - bw * pad)), max(0, int(y0 * h - bh * pad))
    r, b = min(w, int(x1 * w + bw * pad)), min(h, int(y1 * h + bh * pad))
    if r - l < 8 or b - t < 8:
        raise ValueError("box too small")
    return im.crop((l, t, r, b))


PAD = 0.0               # zoom shows just what is in the box (Andrew, 8 Dec), so the two views can be compared


def crop(jpeg: bytes, bbox: list[float]) -> bytes:
    """The box's own recorded pixels, unscaled: the honest side of the side-by-side view."""
    buf = io.BytesIO()
    box_crop(Image.open(io.BytesIO(jpeg)).convert("RGB"), bbox, PAD).save(buf, "JPEG", quality=95)
    return buf.getvalue()


def zoom(jpeg: bytes, bbox: list[float], max_in: int = MAX_IN) -> tuple[bytes, str]:
    """JPEG of the box region at 4x, and the method used ("Real-ESRGAN x4" or "Lanczos x4")."""
    import numpy as np
    c = box_crop(Image.open(io.BytesIO(jpeg)).convert("RGB"), bbox, PAD)
    if max(c.size) > max_in:
        s = max_in / max(c.size)
        c = c.resize((max(1, round(c.width * s)), max(1, round(c.height * s))), Image.LANCZOS)
    sess = _session()
    if sess is None:
        out, how = c.resize((c.width * 4, c.height * 4), Image.LANCZOS), "Lanczos x4 (no SR model here)"
    else:
        x = np.asarray(c, dtype=np.float32).transpose(2, 0, 1)[None] / 255.0
        with _lock:
            y = sess.run(None, {"image": x})[0][0]
        out = Image.fromarray((np.clip(y, 0, 1).transpose(1, 2, 0) * 255).round().astype(np.uint8))
        how = "Real-ESRGAN x4"
    buf = io.BytesIO()
    out.save(buf, "JPEG", quality=90)
    return buf.getvalue(), how
