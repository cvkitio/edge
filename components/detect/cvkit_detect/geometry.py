"""Letterbox maths for the network input (640x640 by default; YOLOX nano/tiny use 416). No Hailo/GStreamer
imports, so it is unit-testable."""

from __future__ import annotations

NET_W = NET_H = 640


def letterbox_geometry(source_size: tuple[int, int] | None,
                       net: tuple[int, int] = (NET_W, NET_H)) -> tuple[float, float, float, float]:
    """(pad_x, pad_y, content_w, content_h) in network pixels for a source letterboxed into the network input."""
    nw, nh = net
    if not source_size:
        return 0.0, 0.0, float(nw), float(nh)
    sw, sh = source_size
    scale = min(nw / sw, nh / sh)
    cw, ch = sw * scale, sh * scale
    return (nw - cw) / 2, (nh - ch) / 2, cw, ch


def unletterbox(box: tuple[float, float, float, float], source_size: tuple[int, int] | None,
                net: tuple[int, int] = (NET_W, NET_H)) -> tuple[float, float, float, float]:
    """Map a box normalised to the padded network input onto the original frame (normalised)."""
    nw, nh = net
    px, py, cw, ch = letterbox_geometry(source_size, net)

    def clamp(v: float) -> float:
        return min(1.0, max(0.0, v))

    x0, y0, x1, y1 = box
    return (clamp((x0 * nw - px) / cw), clamp((y0 * nh - py) / ch),
            clamp((x1 * nw - px) / cw), clamp((y1 * nh - py) / ch))
