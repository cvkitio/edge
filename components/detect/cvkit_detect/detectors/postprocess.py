"""Turn raw detector outputs into boxes: YOLOX and YOLOv8 heads, plus class-aware NMS. NumPy only.

Boxes come out normalised (x0, y0, x1, y1) to the network input, the same convention hailonet uses, so
geometry.unletterbox maps them back onto the camera frame whichever backend produced them.
"""

from __future__ import annotations

import numpy as np

_YOLOX_STRIDES = (8, 16, 32)


def _yolox_grids(w: int, h: int) -> tuple[np.ndarray, np.ndarray]:
    grids, strides = [], []
    for s in _YOLOX_STRIDES:
        gw, gh = w // s, h // s
        xv, yv = np.meshgrid(np.arange(gw), np.arange(gh))
        grids.append(np.stack((xv, yv), 2).reshape(-1, 2))
        strides.append(np.full((gw * gh, 1), s))
    return np.concatenate(grids).astype(np.float32), np.concatenate(strides).astype(np.float32)


def decode_yolox(out: np.ndarray, net_w: int, net_h: int, score_thr: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """YOLOX head, (N, 5 + C) per anchor point: cx, cy, w, h (grid units), objectness, class scores.

    The official ONNX exports (0.1.1rc0) are not decoded in the graph, so add the grid and scale by the
    stride. Score = objectness x class probability. Returns (boxes xyxy normalised, scores, class ids).
    """
    p = out.reshape(-1, out.shape[-1]).astype(np.float32)
    grids, strides = _yolox_grids(net_w, net_h)
    if p.shape[0] != grids.shape[0]:
        raise ValueError(f"YOLOX output has {p.shape[0]} rows, expected {grids.shape[0]} for {net_w}x{net_h}")
    xy = (p[:, :2] + grids) * strides
    wh = np.exp(np.clip(p[:, 2:4], -10, 10)) * strides
    cls = p[:, 5:]
    cid = cls.argmax(1)
    score = p[:, 4] * cls[np.arange(len(cid)), cid]
    keep = score >= score_thr
    xy, wh, score, cid = xy[keep], wh[keep], score[keep], cid[keep]
    boxes = np.concatenate((xy - wh / 2, xy + wh / 2), 1) / np.array([net_w, net_h, net_w, net_h], np.float32)
    return np.clip(boxes, 0, 1), score, cid


def decode_yolov8(out: np.ndarray, net_w: int, net_h: int, score_thr: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """YOLOv8/11 head, (4 + C, N): cx, cy, w, h in pixels, then class scores (no objectness)."""
    p = out.reshape(out.shape[-2], out.shape[-1]).astype(np.float32)
    if p.shape[0] > p.shape[1]:
        p = p.T
    cls = p[4:].T
    cid = cls.argmax(1)
    score = cls[np.arange(len(cid)), cid]
    keep = score >= score_thr
    c = p[:4].T[keep]
    boxes = np.concatenate((c[:, :2] - c[:, 2:] / 2, c[:, :2] + c[:, 2:] / 2), 1)
    boxes /= np.array([net_w, net_h, net_w, net_h], np.float32)
    return np.clip(boxes, 0, 1), score[keep], cid[keep]


def nms(boxes: np.ndarray, scores: np.ndarray, classes: np.ndarray, iou_thr: float = 0.45,
        max_det: int = 100) -> np.ndarray:
    """Class-aware greedy NMS. Returns the indices kept, best score first."""
    if len(boxes) == 0:
        return np.zeros(0, dtype=int)
    # offset boxes by class so different classes never suppress each other
    off = boxes + classes[:, None].astype(np.float32) * 2.0
    x0, y0, x1, y1 = off.T
    area = (x1 - x0) * (y1 - y0)
    order = scores.argsort()[::-1]
    keep = []
    while order.size and len(keep) < max_det:
        i = order[0]
        keep.append(i)
        xx0 = np.maximum(x0[i], x0[order[1:]])
        yy0 = np.maximum(y0[i], y0[order[1:]])
        xx1 = np.minimum(x1[i], x1[order[1:]])
        yy1 = np.minimum(y1[i], y1[order[1:]])
        inter = np.clip(xx1 - xx0, 0, None) * np.clip(yy1 - yy0, 0, None)
        iou = inter / (area[i] + area[order[1:]] - inter + 1e-9)
        order = order[1:][iou <= iou_thr]
    return np.array(keep, dtype=int)
