"""Motion-vector shadow scores in production: do they separate real events from noise?

Reads the hub's DETECT stream (events.detect.* and events.motion.*) since --hours ago and reports, per
camera:
- events by label, with the motion-vector score their end event carried (best box efficiency over the
  event's life), and how many would pass a candidate line (--line, default 0.45)
- gate episodes (events.motion close) with no event at all, and how many of those a motion-vector vote
  would have closed early (largest travel blob below --blob cells)

    python3 tools/mv_stats.py --nats nats://127.0.0.1:14222 --hours 24
"""

from __future__ import annotations

import argparse
import asyncio
import statistics
import time
from collections import defaultdict

from gate_stats import _ts, fetch


def pct(v: list[float], p: float):
    return round(sorted(v)[int(p * (len(v) - 1))], 2) if v else None


def analyse(motion: list[dict], detects: list[dict], line: float, blob: int) -> dict:
    ends = [e for e in detects if e.get("kind") == "end" and "mv" in e]
    out: dict = defaultdict(lambda: {"labels": defaultdict(list), "episodes": 0, "quiet_episodes": 0,
                                     "quiet_low_travel": 0, "sway_frac": None})
    for e in ends:
        eff = (e["mv"] or {}).get("eff", 0.0) if e["mv"] else 0.0
        out[e["camera"]]["labels"][e["label"]].append(eff)
    # an episode is "quiet" if no event started while the gate was open
    starts = defaultdict(list)
    for e in detects:
        if e.get("kind") == "start":
            starts[e["camera"]].append(_ts(e["first_seen"]))
    for m in motion:
        if m.get("kind") != "close" or "mv" not in m:
            continue
        c = out[m["camera"]]
        c["episodes"] += 1
        t1 = m["ts"] if isinstance(m["ts"], (int, float)) else _ts(m["ts"])
        t0 = t1 - m.get("open_s", 0)
        if not any(t0 - 1 <= t <= t1 for t in starts[m["camera"]]):
            c["quiet_episodes"] += 1
            if m["mv"].get("max_travel_blob", 0) < blob:
                c["quiet_low_travel"] += 1
    rep = {}
    for cam, c in sorted(out.items()):
        rep[cam] = {
            "labels": {lab: {"n": len(v), "eff_p10": pct(v, .1), "eff_p50": pct(v, .5),
                             "pass_line": sum(x >= line for x in v)} for lab, v in sorted(c["labels"].items())},
            "episodes": c["episodes"], "quiet_episodes": c["quiet_episodes"],
            "quiet_closable": c["quiet_low_travel"]}
    return rep


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--nats", default="nats://127.0.0.1:4222")
    ap.add_argument("--stream", default="DETECT")
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--line", type=float, default=0.45)
    ap.add_argument("--blob", type=int, default=4)
    a = ap.parse_args(argv)
    motion, detects = asyncio.run(fetch(a.nats, time.time() - a.hours * 3600, a.stream))
    rep = analyse(motion, detects, a.line, a.blob)
    for cam, r in rep.items():
        print(f"{cam}: {r['episodes']} gate episodes with mv, {r['quiet_episodes']} with no event, "
              f"{r['quiet_closable']} of those with travel blob < {a.blob}")
        for lab, s in r["labels"].items():
            print(f"    {lab:10s} n={s['n']:3d}  eff p10 {s['eff_p10']}  p50 {s['eff_p50']}  >= {a.line}: {s['pass_line']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
