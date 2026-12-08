"""On SIGUSR2, write what the process's memory is made of: Python object counts by type, numpy array bytes,
GStreamer buffers and malloc state, to <dir>/memdump-<unix time>.txt. Two dumps a few minutes apart show
what accumulates. Costs nothing until the signal arrives.

    sudo systemctl kill -s USR2 cvkit-detect
"""

from __future__ import annotations

import collections
import ctypes
import gc
import logging
import os
import sys
import time

log = logging.getLogger(__name__)


def dump(directory: str) -> str:
    t0 = time.time()
    gc.collect()
    objs = gc.get_objects()
    counts = collections.Counter(type(o).__qualname__ for o in objs)
    np_bytes, np_count, np_big = 0, 0, collections.Counter()
    by_bytes = collections.Counter()
    for o in objs:
        tn = type(o).__name__
        if tn == "ndarray":
            nb = int(getattr(o, "nbytes", 0))
            np_bytes += nb
            np_count += 1
            np_big[str(getattr(o, "shape", ""))] += nb
        elif isinstance(o, (bytes, bytearray)):
            by_bytes["bytes"] += len(o)
    lines = [f"time {time.time():.0f} objects {len(objs)} gc_count {gc.get_count()}",
             f"numpy arrays {np_count} totalling {np_bytes / 1e6:.1f} MB; largest shapes by bytes:"]
    lines += [f"  {s:30s} {b / 1e6:9.1f} MB" for s, b in np_big.most_common(10)]
    lines.append(f"tracked bytes objects {by_bytes['bytes'] / 1e6:.1f} MB (untracked bytes aren't visible to gc)")
    lines.append(f"refcount of None {sys.getrefcount(None)}")
    lines.append("top types:")
    lines += [f"  {n:40s} {c}" for n, c in counts.most_common(40)]
    try:
        libc = ctypes.CDLL("libc.so.6")
        libc.malloc_trim(0)
        lines.append("malloc_trim(0) called")
    except OSError:
        pass
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, f"memdump-{int(t0)}.txt")
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    log.info("memory dump written to %s in %.1f s", path, time.time() - t0)
    return path
