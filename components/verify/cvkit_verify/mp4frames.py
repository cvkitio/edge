"""Frame times of an MP4's video track, read from its sample tables, so the player can step one frame at a time.

Edge clips are muxed with each frame's arrival time (clips.py), so frames are not evenly spaced (77-127 ms apart
at 10 fps): stepping by a fixed 1/fps would skip or repeat frames. This reads the real presentation times
(stts + ctts, shifted by the edit list the browser applies) and the keyframes (stss). Standard library only.
"""

from __future__ import annotations

import struct


def _boxes(b: bytes, start: int = 0, end: int | None = None):
    end = len(b) if end is None else end
    i = start
    while i + 8 <= end:
        size, kind = struct.unpack(">I4s", b[i:i + 8])
        hdr = 8
        if size == 1:
            size, hdr = struct.unpack(">Q", b[i + 8:i + 16])[0], 16
        elif size == 0:
            size = end - i
        if size < hdr or i + size > end:
            return
        yield kind.decode("latin-1"), i + hdr, i + size
        i += size


def _child(b: bytes, s: int, e: int, kind: str):
    return next(((cs, ce) for k, cs, ce in _boxes(b, s, e) if k == kind), None)


def _path(b: bytes, s: int, e: int, *kinds: str):
    for k in kinds:
        r = _child(b, s, e, k)
        if r is None:
            return None
        s, e = r
    return s, e


def frames(b: bytes) -> dict:
    """{"times": [s, ...] sorted presentation times, "keys": [frame index, ...], "timescale": int}."""
    moov = _path(b, 0, len(b), "moov")
    if moov is None:
        raise ValueError("no moov box")
    for k, ts, te in _boxes(b, *moov):
        if k != "trak":
            continue
        mdia = _path(b, ts, te, "mdia")
        hdlr = mdia and _child(b, *mdia, "hdlr")
        if not hdlr or b[hdlr[0] + 8:hdlr[0] + 12] != b"vide":
            continue
        mdhd = _child(b, *mdia, "mdhd")
        v = b[mdhd[0]]
        scale = struct.unpack(">I", b[mdhd[0] + (20 if v == 1 else 12):][:4])[0]
        stbl = _path(b, *mdia, "minf", "stbl")
        dts, t = [], 0
        s, _ = _child(b, *stbl, "stts")
        for j in range(struct.unpack(">I", b[s + 4:s + 8])[0]):
            n, d = struct.unpack(">II", b[s + 8 + 8 * j:s + 16 + 8 * j])
            for _ in range(n):
                dts.append(t)
                t += d
        pts = list(dts)
        ctts = _child(b, *stbl, "ctts")
        if ctts:
            s, _ = ctts
            ver, i = b[s], 0
            for j in range(struct.unpack(">I", b[s + 4:s + 8])[0]):
                n, off = struct.unpack(">I" + ("i" if ver else "I"), b[s + 8 + 8 * j:s + 16 + 8 * j])
                for _ in range(n):
                    if i < len(pts):
                        pts[i] += off
                    i += 1
        shift = 0     # edit list: the media time shown at presentation time 0
        elst = _path(b, ts, te, "edts", "elst")
        if elst:
            s, _ = elst
            ver = b[s]
            if struct.unpack(">I", b[s + 4:s + 8])[0]:
                shift = struct.unpack(">q" if ver else ">i", b[s + 8 + (8 if ver else 4):][:8 if ver else 4])[0]
                shift = max(shift, 0)
        keys = []
        stss = _child(b, *stbl, "stss")
        order = sorted(range(len(pts)), key=pts.__getitem__)
        rank = {orig: r for r, orig in enumerate(order)}
        if stss:
            s, _ = stss
            for j in range(struct.unpack(">I", b[s + 4:s + 8])[0]):
                n = struct.unpack(">I", b[s + 8 + 4 * j:s + 12 + 4 * j])[0] - 1
                if n in rank:
                    keys.append(rank[n])
        else:
            keys = list(range(len(pts)))
        return {"times": [round((pts[o] - shift) / scale, 6) for o in order], "keys": sorted(keys), "timescale": scale}
    raise ValueError("no video track")
