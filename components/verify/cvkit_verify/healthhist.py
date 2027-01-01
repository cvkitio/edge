"""Edge health over time for the console's Health page: one point per edge heartbeat (``edge.status``).

Each point flattens the heartbeat into the numbers the charts draw: CPU, memory, network, storage, Tier 1
slots and queue, the shared model's load, and detections. Counters in the heartbeat (events published,
frames dropped, slot waits) become per-minute rates between two heartbeats; a counter that goes down means
the edge restarted, so that interval counts from zero.

Kept in memory (24 h at the default 30 s heartbeat = 2,880 points per edge) and saved to KV every few
minutes at 2-minute resolution, so a console restart or deploy keeps the history.
"""

from __future__ import annotations

import json
from collections import deque

KEEP_S = 24 * 3600
MAX_POINTS = 3000
SAVE_STEP_S = 120

# what each chart field is, from the heartbeat (path into the doc) -- gauges, read as they are
GAUGES = {
    "cpu_proc": ("sys", "cpu_proc_pct"), "cpu_host": ("sys", "cpu_host_pct"), "cpu_limit": ("sys", "cpu_limit_cores"),
    "load1": ("sys", "load1"), "cores": ("sys", "cores"),
    "mem_host": ("sys", "mem_host_pct"), "mem_cg": ("sys", "mem_cg_pct"), "rss_mb": ("sys", "rss_mb"),
    "net_rx": ("sys", "net_rx_kbps"), "net_tx": ("sys", "net_tx_kbps"),
    "disk": ("sys", "disk_pct"), "clips_mb": ("sys", "clips_mb"),
    "slots": ("tier1", "slots"), "busy_avg": ("tier1", "busy_avg"), "busy_peak": ("tier1", "busy_peak"),
    "waiting_peak": ("tier1", "waiting_peak"), "waiting": ("tier1", "waiting"),
    "backlog": ("tier1", "backlog_frames"), "backlog_s": ("tier1", "backlog_s"),
    "runs_ps": ("tier1", "runs_per_s"), "infer_ms": ("tier1", "infer_ms"), "infer_p95": ("tier1", "infer_p95_ms"),
    "wait_ms": ("tier1", "wait_ms"), "wait_p95": ("tier1", "wait_p95_ms"), "inflight": ("tier1", "inflight_peak"),
    "model_busy": ("tier1", "model_busy"), "queue": ("queue",),
}
# counters -> per-minute rates
COUNTERS = {"events_pm": ("published",), "dropped_pm": ("tier1", "dropped"), "denied_pm": ("tier1", "denied")}
FIELDS = ["t", *GAUGES, *COUNTERS, "cams", "playing", "gates_open", "tier1_fps", "cam_fps"]


def _get(d: dict, path: tuple):
    for k in path:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d if isinstance(d, (int, float)) and not isinstance(d, bool) else None


def point(d: dict, prev: dict | None) -> dict:
    """One chart point from a heartbeat (``d["_received"]`` is its time) and the edge's previous heartbeat."""
    t = float(d.get("_received") or 0)
    p = {"t": round(t, 1), **{k: _get(d, path) for k, path in GAUGES.items()}}
    cams = d.get("cameras") or {}
    p["cams"] = len(cams)
    p["playing"] = sum(1 for c in cams.values() if c.get("state") == "playing")
    p["gates_open"] = sum(1 for c in cams.values() if c.get("gate") == "open")
    # frames per second the cameras asked Tier 1 to look at (demand) and decoded in all (load on the box)
    p["tier1_fps"] = round(sum(float(c.get("tier1_fps") or 0) for c in cams.values()), 2)
    p["cam_fps"] = round(sum(float(c.get("fps") or 0) for c in cams.values()), 2)
    for k, path in COUNTERS.items():
        now_v, was = _get(d, path), _get(prev, path) if prev else None
        dt = t - float((prev or {}).get("_received") or 0)
        if now_v is None or was is None or dt <= 0 or dt > 900:
            p[k] = None
        else:
            p[k] = round((now_v - was if now_v >= was else now_v) / dt * 60, 1)   # went down: edge restarted
    return p


class History:
    def __init__(self):
        self.points: dict[str, deque] = {}     # "site.edge" -> points, oldest first
        self.last: dict[str, dict] = {}        # "site.edge" -> previous heartbeat (for counter rates)
        self.dirty: set[str] = set()

    def add(self, d: dict) -> None:
        k = f"{d.get('site', '')}.{d.get('edge', '')}"
        q = self.points.setdefault(k, deque(maxlen=MAX_POINTS))
        p = point(d, self.last.get(k))
        if q and p["t"] <= q[-1]["t"]:
            return
        q.append(p)
        self.last[k] = d
        while q and q[0]["t"] < p["t"] - KEEP_S:
            q.popleft()
        self.dirty.add(k)

    def series(self, key: str, since: float = 0, max_points: int = 720) -> dict:
        """Columns for the charts (``{"t": [...], "cpu_proc": [...], ...}``), thinned to about max_points."""
        pts = [p for p in self.points.get(key, ()) if p["t"] >= since]
        step = max(1, -(-len(pts) // max_points))
        pts = [thin(pts[i:i + step]) for i in range(0, len(pts), step)] if step > 1 else pts
        return {f: [p.get(f) for p in pts] for f in FIELDS}

    def keys(self) -> list[str]:
        return sorted(self.points)

    # -- saving in KV ---------------------------------------------------------------------------------------
    def dump(self, key: str) -> bytes:
        pts = list(self.points.get(key, ()))
        out, bucket = [], None
        for p in pts:                       # 2-minute resolution is plenty for a restored day
            b = int(p["t"] // SAVE_STEP_S)
            if b != bucket:
                out.append(p)
                bucket = b
        return json.dumps({"fields": FIELDS, "rows": [[p.get(f) for f in FIELDS] for p in out]},
                          separators=(",", ":")).encode()

    def load(self, key: str, raw: bytes) -> None:
        doc = json.loads(raw)
        fields = doc.get("fields") or []
        q = self.points.setdefault(key, deque(maxlen=MAX_POINTS))
        old = [dict(zip(fields, r)) for r in doc.get("rows", [])]
        merged = sorted([*old, *q], key=lambda p: p.get("t") or 0)
        q.clear()
        q.extend(merged[-MAX_POINTS:])


def thin(group: list[dict]) -> dict:
    """Several points as one: peaks keep their maximum (a spike must stay visible), the rest are averaged."""
    out = {"t": group[-1]["t"]}
    for f in FIELDS[1:]:
        vs = [p[f] for p in group if p.get(f) is not None]
        if not vs:
            out[f] = None
        elif f in ("busy_peak", "waiting_peak", "inflight", "infer_p95", "wait_p95", "backlog", "backlog_s"):
            out[f] = max(vs)
        else:
            out[f] = round(sum(vs) / len(vs), 2)
    return out
