"""Tier 0 gate performance from what the edge already publishes: no traces, no shadow run.

Reads `events.motion.*` (gate open/close) and `events.detect.*` (Tier 1 start events) from the hub's DETECT
stream and reports, per camera and per day:

  duty        share of camera-time the gate was open, i.e. the Hailo was decoding and running YOLO
  opens/h     how often the gate opened
  open_p50/90 how long it stayed open (s)
  capped      opens that hit max_open_s: the gate was forced shut, typically a scene that never goes quiet
              (trees in wind, rain, a flickering light)
  by_floor    share of opens raised by the quiet-floor rule (the rest by the emd z-score)
  yield       share of opens during which Tier 1 started at least one event; low yield + high duty means the
              gate is spending Hailo time on motion nobody cares about
  saved       1 - duty: Hailo time the gate saved against running YOLO on every frame
  missed      (shadow mode only) Tier 1 events that started while the gate was closed: true misses

  PYTHONPATH=. python tools/gate_stats.py --nats nats://127.0.0.1:4222 --days 7 [--json out.json]

The analysis is pure (`analyse`), so it is unit-tested without NATS.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import re
import statistics
import sys
from collections import defaultdict

MAX_OPEN_S = 120.0     # GateConfig.max_open_s default; closes at or past this were forced
EVENT_GRACE_S = 5.0    # an event starting this soon after a close still belongs to that open (track confirm lag)


def _ts(v) -> float:
    if isinstance(v, (int, float)):
        return float(v)
    return dt.datetime.fromisoformat(v).timestamp()


def intervals(motion: list[dict], until: float) -> list[dict]:
    """Pair open/close messages per camera into intervals. An open with no close runs to `until`."""
    out, opened = [], {}
    for m in sorted(motion, key=lambda m: m["ts"]):
        key = (m["site"], m["camera"])
        if m["kind"] == "open":
            if key in opened:   # lost close (restart): end the old one at the new open
                o = opened.pop(key)
                out.append({**o, "end": m["ts"], "capped": False, "lost_close": True})
            opened[key] = {"site": m["site"], "camera": m["camera"], "start": m["ts"], "mode": m.get("mode", "on"),
                           "reason": m.get("reason") or (f"z={m['z']}" if m.get("z") is not None else "")}
        elif m["kind"] == "close" and key in opened:
            o = opened.pop(key)
            out.append({**o, "end": m["ts"], "capped": m.get("open_s", 0) >= MAX_OPEN_S - 0.5, "lost_close": False})
    for o in opened.values():
        out.append({**o, "end": until, "capped": False, "lost_close": False})
    return out


def analyse(motion: list[dict], detects: list[dict], t0: float, t1: float, exclude: str = "") -> dict:
    """Per-camera and per-camera-day gate stats over [t0, t1). `exclude` is a regex of camera names to skip."""
    names = {m["camera"] for m in motion} | {d["camera"] for d in detects}
    # load-test copies are named <camera>-<n> next to the real <camera>
    copies = {n for n in names if re.fullmatch(r"(.+)-\d+", n) and re.fullmatch(r"(.+)-\d+", n).group(1) in names}
    rx = re.compile(exclude) if exclude else None
    skip = {n for n in names if n in copies or (rx and rx.search(n))}
    motion = [m for m in motion if m["camera"] not in skip]
    detects = [d for d in detects if d["camera"] not in skip]
    first_seen: dict = {}
    for m in motion:
        k = (m["site"], m["camera"])
        first_seen[k] = min(first_seen.get(k, m["ts"]), m["ts"])
    ivs = [i for i in intervals(motion, t1) if i["end"] > t0 and i["start"] < t1]
    starts = defaultdict(list)
    for d in detects:
        if d.get("kind") == "start":
            starts[(d["site"], d["camera"])].append(_ts(d.get("first_seen") or d["ts"]))
    for v in starts.values():
        v.sort()

    def summarise(sel: list[dict], ev: list[float], span: float) -> dict:
        open_s = [min(i["end"], t1) - max(i["start"], t0) for i in sel]
        dur = sorted(i["end"] - i["start"] for i in sel)
        hit, inside = 0, 0
        for i in sorted(sel, key=lambda i: i["start"]):
            lo, hi = i["start"], i["end"] + EVENT_GRACE_S
            if any(lo <= e < hi for e in ev):
                hit += 1
        for e in ev:
            if any(i["start"] <= e < i["end"] + EVENT_GRACE_S for i in sel):
                inside += 1
        shadow = sel and all(i["mode"] == "shadow" for i in sel)
        n = len(sel)
        duty = sum(open_s) / span if span else 0.0
        return {
            "opens": n, "opens_per_h": round(n / (span / 3600), 2) if span else 0.0,
            "duty": round(min(duty, 1.0), 4), "saved": round(1 - min(duty, 1.0), 4),
            "open_p50": round(statistics.median(dur), 1) if dur else 0.0,
            "open_p90": round(dur[int(0.9 * (len(dur) - 1))], 1) if dur else 0.0,
            "capped": sum(i["capped"] for i in sel),
            "by_floor": round(sum(i["reason"].startswith("floor") for i in sel) / n, 3) if n else 0.0,
            "events": len(ev), "yield": round(hit / n, 3) if n else 0.0,
            "missed": (len(ev) - inside) if shadow else None,
            "mode": "shadow" if shadow else ("on" if sel else ""),
        }

    cams = sorted({(i["site"], i["camera"]) for i in ivs} | {k for k in starts})
    out = {"from": t0, "to": t1, "cameras": {}, "days": {}}
    for site, cam in cams:
        sel = [i for i in ivs if (i["site"], i["camera"]) == (site, cam)]
        ev = [e for e in starts.get((site, cam), []) if t0 <= e < t1]
        # a camera added part-way through is measured from its first message, not from t0
        first = min([i["start"] for i in sel] + ev + [t1])
        c0 = max(t0, first_seen.get((site, cam), first))
        out["cameras"][f"{site}/{cam}"] = {**summarise(sel, ev, t1 - c0), "hours": round((t1 - c0) / 3600, 1)}
        day = dt.datetime.fromtimestamp(c0, dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        while day.timestamp() < t1:
            d0, d1 = max(day.timestamp(), c0), min(day.timestamp() + 86400, t1)
            dsel = [i for i in sel if i["end"] > d0 and i["start"] < d1]
            # clip to the day for duty
            clipped = [{**i, "start": max(i["start"], d0), "end": min(i["end"], d1)} for i in dsel]
            dev = [e for e in ev if d0 <= e < d1]
            s = summarise(clipped, dev, d1 - d0)
            for k in ("capped", "open_p50", "open_p90"):     # use unclipped durations for these
                s[k] = summarise(dsel, dev, d1 - d0)[k]
            out["days"].setdefault(f"{site}/{cam}", {})[day.date().isoformat()] = s
            day += dt.timedelta(days=1)
    return out


async def fetch(url: str, t0: float, stream: str = "DETECT") -> tuple[list[dict], list[dict]]:
    import nats
    from nats.js.api import ConsumerConfig, DeliverPolicy
    nc = await nats.connect(url)
    js = nc.jetstream()
    start = dt.datetime.fromtimestamp(t0, dt.timezone.utc)
    out = {"events.motion.>": [], "events.detect.>": []}
    for subj, acc in out.items():
        sub = await js.subscribe(subj, stream=stream, ordered_consumer=True,
                                 config=ConsumerConfig(deliver_policy=DeliverPolicy.BY_START_TIME,
                                                       opt_start_time=start.isoformat()))
        while True:
            try:
                m = await sub.next_msg(timeout=3)
            except asyncio.TimeoutError:
                break
            try:
                acc.append(json.loads(m.data))
            except ValueError:
                pass
            if m.metadata.num_pending == 0:
                break
        await sub.unsubscribe()
    await nc.close()
    return out["events.motion.>"], out["events.detect.>"]


def table(rep: dict) -> str:
    cols = ("hours", "opens", "opens_per_h", "duty", "open_p50", "open_p90", "capped", "by_floor", "events", "yield", "missed")
    w = max(len(k) for k in rep["cameras"]) if rep["cameras"] else 10
    lines = [f"{'camera':<{w}} " + " ".join(f"{c:>11}" for c in cols)]
    for k, s in rep["cameras"].items():
        lines.append(f"{k:<{w}} " + " ".join(f"{'-' if s[c] is None else s[c]:>11}" for c in cols))
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--nats", default="nats://127.0.0.1:4222")
    ap.add_argument("--stream", default="DETECT")
    ap.add_argument("--days", type=float, default=7)
    ap.add_argument("--exclude", default=r"^busy|^replay|^test$",
                    help="regex of camera names to leave out (default: test feeds; <camera>-<n> load-test "
                         "copies are always left out)")
    ap.add_argument("--json", help="write the full report (per camera and per day) here")
    a = ap.parse_args(argv)
    t1 = dt.datetime.now(dt.timezone.utc).timestamp()
    t0 = t1 - a.days * 86400
    motion, detects = asyncio.run(fetch(a.nats, t0, a.stream))
    rep = analyse(motion, detects, t0, t1, a.exclude)
    print(table(rep))
    if a.json:
        with open(a.json, "w") as f:
            json.dump(rep, f, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
