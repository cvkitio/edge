"""Run a clip through cvkit-detect's motion-vector probe and check the scores, inside a release artefact.

    python3 mvprobe_check.py walker_320x180.h265 [walker_320x180.h264 ...]

The clips are components/emd/tests/fixtures/mvprobe (make_fixture.sh): Annex B with access unit
delimiters, 320x180 at 15 fps, a square walking right and another swaying in place. For each clip it
prints the probe's scores for the walker and the swayer and fails unless the walker reads as travel and
the swayer does not. Needs only cvkit_detect and numpy (no pytest), so it runs in the container image.
"""
import logging
import sys
from pathlib import Path

from cvkit_detect.motionvectors import CODECS, MotionVectorProbe, MVConfig, load_library

W, H, FPS = 320, 180, 15


def access_units(data: bytes, hevc: bool) -> list[bytes]:
    starts = [i for i in range(len(data) - 4) if data[i:i + 3] == b"\0\0\1" and
              (((data[i + 3] >> 1) & 0x3F) == 35 if hevc else (data[i + 3] & 0x1F) == 9)]
    starts = [s - 1 if s and data[s - 1] == 0 else s for s in starts]
    return [data[a:b] for a, b in zip(starts, starts[1:] + [len(data)])]


def check(path: Path) -> bool:
    codec = "h265" if path.suffix in (".h265", ".hevc") else "h264"
    aus = access_units(path.read_bytes(), hevc=codec == "h265")
    p = MotionVectorProbe(MVConfig(), codec, path.name)
    if not p.supported:
        print(f"MVPROBE FAIL {path.name}: {codec} not supported by this probe")
        return False
    t0 = 1000.0
    p.start(t0, [])
    for i, au in enumerate(aus):
        p.feed(au, i % 30 == 0, t0 + i / FPS)
    p.drain(20)
    n = len(aus)
    walker = p.score_box(((10 + 5 * (n - 30)) / W, 40 / H, (42 + 5 * n) / W, 72 / H))
    swayer = p.score_box((200 / W, 120 / H, 290 / W, 152 / H))
    st = p.stats()
    p.close()
    ok = (bool(walker) and walker["active"] > 0 and walker["eff"] > 0.6 and walker["travel"] > 0.5
          and (not swayer or swayer["active"] == 0 or swayer["eff"] < walker["eff"] - 0.3)
          and st["mv_frames"] >= n - 3)
    print(f"MVPROBE {'PASS' if ok else 'FAIL'} {path.name} ({codec}, {n} access units): walker {walker}, "
          f"swayer {swayer}; decoded {st['decoded']}, with vectors {st['mv_frames']}, "
          f"mvs_only {st['mvs_only']}, {st['ms_per_frame']} ms/frame")
    return ok


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    lib = load_library()   # logs "motion vectors: <path> (<libavcodec>); H.265: yes|no"
    if not lib.emd_mvprobe_codec_supported(CODECS["h265"]):
        print("MVPROBE FAIL: this probe's libavcodec exports no H.265 motion vectors")
        return 1
    results = [check(Path(a)) for a in sys.argv[1:]]
    return 0 if results and all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
