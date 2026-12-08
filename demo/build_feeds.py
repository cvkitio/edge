"""Build the public demo's camera feeds from licence-safe recordings.

Reads the dataset catalogue's demo-feeds.csv (see planning/research/test-data.md), keeps only footage that
may be shown publicly and used commercially (CC BY 4.0, CC BY-SA, public domain; no NC, no "research only",
no VIRAT), static cameras only, and re-encodes each pick the way a camera's sub-stream looks:
H.264, 640x360, 10 fps, 1 s keyframe interval, no B-frames, no audio. Writes:

    <out>/feeds/<name>.mp4     looped by the stream server (mediamtx) as rtsp://<host>:8554/<name>
    <out>/feeds.json           name, source, scene, licence, attribution, duration
    <out>/ATTRIBUTION.md       the credits the demo page must show

    python3 demo/build_feeds.py --csv /srv/data/cvkit/datasets/demo-feeds.csv --out /srv/data/cvkit/demo -n 40 --cap caviar=2

ffmpeg (CLI) is used here only: this is build tooling, never shipped in the product.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
from collections import defaultdict

OK = ("CC BY 4.0", "CC BY-SA", "Public Domain", "CC0", "CDLA")


def usable(row: dict) -> bool:
    lic = row.get("licence", "")
    return (lic.startswith(OK) and "NC" not in lic and "ND" not in lic
            and row.get("static_camera", "").startswith("yes") and row.get("public_demo", "").startswith("yes"))


def pick(rows: list[dict], n: int, cap: dict[str, int] | None = None) -> list[dict]:
    """Spread picks across sources and scenes, preferring active and longer clips, so the wall looks varied.

    cap limits a source to that many feeds. The picks over a cap are swapped, in place, for the next pick of
    the scene with the most left, so every other feed keeps its number (and its already-encoded file).
    """
    by_scene = defaultdict(list)
    for r in rows:
        by_scene[(r["source"], r["scene_type"])].append(r)
    for v in by_scene.values():
        v.sort(key=lambda r: (-float(r.get("burst_frac") or 0), -float(r.get("duration_s") or 0)))
    out = []
    while len(out) < n and any(by_scene.values()):
        for k in list(by_scene):
            if by_scene[k] and len(out) < n:
                out.append(by_scene[k].pop(0))
    cap = cap or {}
    seen: dict[str, int] = defaultdict(int)
    for i, r in enumerate(out):
        seen[r["source"]] += 1
        if seen[r["source"]] > cap.get(r["source"], n):
            spare = [k for k in by_scene if by_scene[k] and seen[k[0]] < cap.get(k[0], n)]
            if spare:
                out[i] = by_scene[max(spare, key=lambda k: len(by_scene[k]))].pop(0)
                seen[r["source"]] -= 1
                seen[out[i]["source"]] += 1
    return out


def name_for(r: dict, i: int) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", f"{r['source']}-{os.path.splitext(os.path.basename(r['path']))[0]}".lower())
    return f"{i:02d}-{base}"[:48].strip("-")


def encode(src: str, dst: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", src, "-an",
                    "-vf", "scale=640:360:force_original_aspect_ratio=decrease,pad=640:360:(ow-iw)/2:(oh-ih)/2,fps=10",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-g", "10", "-keyint_min", "10",
                    "-sc_threshold", "0", "-bf", "0", "-pix_fmt", "yuv420p", "-movflags", "+faststart", dst],
                   check=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("-n", type=int, default=32)
    ap.add_argument("--cap", nargs="*", default=[], metavar="SOURCE=N",
                    help="at most N feeds from SOURCE, e.g. caviar=2 (short, busy, noisy loops: the gate stays open)")
    a = ap.parse_args()
    cap = {k: int(v) for k, v in (c.split("=") for c in a.cap)}
    rows = [r for r in csv.DictReader(open(a.csv)) if usable(r) and os.path.exists(r["path"])]
    picks = pick(rows, a.n, cap)
    os.makedirs(os.path.join(a.out, "feeds"), exist_ok=True)
    meta = []
    for i, r in enumerate(picks, 1):
        name = name_for(r, i)
        dst = os.path.join(a.out, "feeds", name + ".mp4")
        if not os.path.exists(dst):
            encode(r["path"], dst)
        meta.append({"name": name, "source": r["source"], "scene": r["scene_type"], "licence": r["licence"],
                     "attribution": r.get("source", ""), "duration_s": float(r.get("duration_s") or 0),
                     "activity": float(r.get("burst_frac") or 0), "original": os.path.basename(r["path"])})
        print(f"{name:48s} {r['licence']:22s} {r['scene_type'][:40]}", flush=True)
    json.dump(meta, open(os.path.join(a.out, "feeds.json"), "w"), indent=1)
    srcs = sorted({m["source"] for m in meta})
    with open(os.path.join(a.out, "ATTRIBUTION.md"), "w") as f:
        f.write("# Demo footage credits\n\nThe demo cameras replay public recordings, re-encoded to 640x360 at 10 fps.\n\n")
        for s in srcs:
            lic = sorted({m["licence"] for m in meta if m["source"] == s})
            f.write(f"- **{s}**: {', '.join(lic)}. {sum(m['source'] == s for m in meta)} feed(s). "
                    f"See the source's SOURCE.md for the required citation.\n")
    print(f"{len(meta)} feeds from {len(srcs)} sources -> {a.out}")


if __name__ == "__main__":
    main()
