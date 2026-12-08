"""Run the live motion-vector probe (libemd_mvprobe.so) over raw H.264 / H.265 clips and compare them.

Point it at the same scene recorded in both codecs at the same time (an Axis camera gives either per
RTSP session: ``videocodec=h264`` / ``videocodec=h265``) to check that H.265 cameras get the scores H.264
ones do. With one clip it just reports that clip. No PyAV: clips go through the same C code, decoder
options and grid as the detector (sync mode), so it also measures what the probe costs on this machine.

    python tools/mv_codec_compare.py --fps 10 scene.h264 scene.h265
    python tools/mv_codec_compare.py --fps 15 --json out.json clip.h265

Clips are Annex B elementary streams (``.h264`` / ``.h265``; ``--codec`` to override), for example from
``gst-launch-1.0 rtspsrc location=... ! rtph265depay ! h265parse config-interval=-1 !
video/x-h265,stream-format=byte-stream,alignment=au ! filesink location=scene.h265``. Access unit
delimiters are not needed.

Prints, per clip: frames decoded and how many carried vectors, ms per frame (decode + scoring), and the
per-second cell counts (travel, largest travel blob, active, sway, jitter) as means; for a pair, the
per-second correlation of travel and of active cells between the two.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cvkit_detect.motionvectors import MVConfig, MotionVectorProbe, libav_info, load_library  # noqa: E402

KEYS = ("travel", "travel_blob", "active", "sway", "jitter")


def nal_units(data: bytes):
    """(offset of the start code, offset of the NAL header) for each NAL unit of an Annex B stream."""
    i, n = 0, len(data)
    while True:
        i = data.find(b"\x00\x00\x01", i)
        if i < 0 or i + 3 >= n:
            return
        start = i - 1 if i > 0 and data[i - 1] == 0 else i
        yield start, i + 3
        i += 3


def access_units(data: bytes, codec: str) -> list[bytes]:
    """Split an Annex B stream into access units (H.264 7.4.1.2.3, H.265 7.4.2.4.4): a new one starts at
    an AUD, parameter set or prefix SEI that follows a picture's slices, or at a slice that is the first
    of its picture."""
    hevc = codec == "h265"
    aus, cur_start, have_vcl = [], None, False
    for start, h in nal_units(data):
        if hevc:
            t = (data[h] >> 1) & 0x3F
            vcl = t < 32
            first = vcl and h + 2 < len(data) and bool(data[h + 2] & 0x80)  # first_slice_segment_in_pic_flag
            leading = t in (32, 33, 34, 35, 39) or 41 <= t <= 44            # VPS SPS PPS AUD prefix-SEI ...
        else:
            t = data[h] & 0x1F
            vcl = 1 <= t <= 5
            first = vcl and h + 1 < len(data) and bool(data[h + 1] & 0x80)  # first_mb_in_slice == 0
            leading = t in (6, 7, 8, 9) or 14 <= t <= 18
        if cur_start is None:
            cur_start = start
        elif have_vcl and (leading or first):
            aus.append(data[cur_start:start])
            cur_start, have_vcl = start, False
        have_vcl = have_vcl or vcl
    if cur_start is not None and have_vcl:
        aus.append(data[cur_start:])
    return aus


def is_key(au: bytes, codec: str) -> bool:
    for _, h in nal_units(au):
        t = (au[h] >> 1) & 0x3F if codec == "h265" else au[h] & 0x1F
        if (codec == "h265" and 16 <= t <= 21) or (codec == "h264" and t == 5):
            return True
    return False


def run(path: str, codec: str, fps: float, cfg: MVConfig) -> dict:
    aus = access_units(Path(path).read_bytes(), codec)
    p = MotionVectorProbe(cfg, codec, Path(path).name)
    if not p.supported:
        return {"clip": path, "codec": codec, "error": "this libavcodec gives no motion vectors for " + codec}
    ticks, t0, last = [], 1000.0, None
    w0 = time.perf_counter()
    p.start(t0, [])
    for i, au in enumerate(aus):
        t = t0 + i / fps
        p.feed(au, is_key(au, codec), t)
        if last is None or t - last >= 1.0:
            last = t
            s = p.summary()
            if s is not None:
                ticks.append(s)
    ep = p.stop(t0 + len(aus) / fps)
    wall = time.perf_counter() - w0
    st = p.stats()
    p.close()
    out = {"clip": path, "codec": codec, "access_units": len(aus), "decoded": st["decoded"],
           "mv_frames": st["mv_frames"], "mvs_only": st["mvs_only"], "ms_per_frame": st["ms_per_frame"],
           "wall_ms_per_au": round(1000 * wall / max(len(aus), 1), 3), "episode": ep, "ticks": ticks}
    for k in KEYS:
        out["mean_" + k] = round(float(np.mean([s[k] for s in ticks])), 2) if ticks else None
    return out


def corr(a: list[dict], b: list[dict], key: str) -> float:
    n = min(len(a), len(b))
    x = np.array([s[key] for s in a[:n]], float)
    y = np.array([s[key] for s in b[:n]], float)
    if n < 3 or not x.std() or not y.std():
        return math.nan
    return float(np.corrcoef(x, y)[0, 1])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("clips", nargs="+", help="one clip, or two of the same scene (e.g. .h264 and .h265)")
    ap.add_argument("--fps", type=float, default=10.0, help="the clips' frame rate (default 10)")
    ap.add_argument("--codec", choices=("h264", "h265"), help="codec of every clip (default: from the extension)")
    ap.add_argument("--json", help="write the full results (with per-second summaries) here")
    a = ap.parse_args()
    cfg = MVConfig(sync=True)
    lib = load_library()
    print(libav_info(lib))
    res = []
    for c in a.clips:
        codec = a.codec or ("h265" if Path(c).suffix.lower() in (".h265", ".hevc", ".265") else "h264")
        r = run(c, codec, a.fps, cfg)
        res.append(r)
        if "error" in r:
            print(f"{Path(c).name} ({codec}): {r['error']}")
            continue
        print(f"{Path(c).name} ({codec}): {r['decoded']}/{r['access_units']} frames decoded, {r['mv_frames']} with "
              f"vectors, {r['ms_per_frame']} ms/frame{' (mvs_only)' if r['mvs_only'] else ''}; per second: " +
              ", ".join(f"{k} {r['mean_' + k]}" for k in KEYS))
    ok = [r for r in res if "error" not in r]
    if len(ok) == 2:
        print(f"per-second correlation: travel r = {corr(ok[0]['ticks'], ok[1]['ticks'], 'travel'):.3f}, "
              f"active r = {corr(ok[0]['ticks'], ok[1]['ticks'], 'active'):.3f}")
    if a.json:
        Path(a.json).write_text(json.dumps(res, indent=1))


if __name__ == "__main__":
    main()
