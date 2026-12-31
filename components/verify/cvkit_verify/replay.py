"""Record vision verdicts and replay them: a model's answers for looped footage, without the model.

The public demo replays the same recordings in a loop, so the vision model would be asked the same question about
the same picture once a loop, forever. ``vision_cache`` in the verify config records each answer once (``record``)
and then answers from the recording (``replay``), so the demo shows real verdicts and never calls the model:

  [vision_cache]
  mode = "replay"                      # off (default) | record | replay
  path = "/data/vision-cache.jsonl"    # one JSON line per recorded verdict
  object = "cvkit_vision_cache/cache.jsonl"   # or: a NATS object store bucket/name (read at start; record writes both)
  max_usd = 1.0                        # record: stop calling the model once the recording has cost this much
  near = 0.25                          # match score for a hit (lower is closer; see ``score``)
  loose = 0.60                         # optional looser score for a "nearest" answer from the same camera; 0 = off
  loops = {"cam-a" = 300.23}           # each camera's loop length in seconds (the feed's duration), when known

The events carry no playback position (no PTS or file offset), and on each pass the detector starts a track a frame
or two apart, or not at all, so an exact match never happens. A recorded verdict is found by its nearest neighbour
instead, among the recordings of the same camera, label family and prompt:

  - where in the loop it happened: the event's time modulo the camera's loop length (``loops``). The stream server
    plays each file in real time, so on the demo the same moment recurs within a few tenths of a second, loop after
    loop. The phase drifts slowly, and jumps when the stream server restarts a feed, so each camera keeps a drift
    estimate (``Phase``), corrected on every close match and re-anchored when several clear visual matches agree.
  - where the box is (distance between box centres: the start event's box is from a later frame than its time, so
    the same object's box moves a little between passes),
  - what is in it (a 64-bit difference hash of the box, grey, 9x8) and, without loop lengths, what the whole frame
    looks like (a 256-bit difference hash, grey, 17x16).

The prompt key is a hash of the system prompt, the watch phrases asked on that camera and the known subjects'
names: change a rule's phrase and that camera's recordings stop matching (record again); other cameras keep theirs.
Rule answers are stored as the phrases the model saw, so renaming a rule keeps them.

Record is resumable: it answers from the recording first and only calls the model on a miss, and ``max_usd`` is the
total over the whole file, so running it again picks up where it stopped and never spends past the cap.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import logging
import os
from dataclasses import dataclass, field

from PIL import Image

from . import vision

log = logging.getLogger("cvkit_verify.replay")
MODES = ("off", "record", "replay")
SCHEMA = 1


@dataclass
class CacheConfig:
    mode: str = "off"
    path: str = ""
    object: str = ""            # "bucket/name" in the NATS object store
    max_usd: float = 1.0
    near: float = 0.25
    loose: float = 0.0
    loops: dict[str, float] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: dict | None) -> "CacheConfig":
        c = cls(**{k: v for k, v in (d or {}).items() if k in cls.__dataclass_fields__})
        if c.mode not in MODES:
            raise ValueError(f"[vision_cache] mode must be one of {', '.join(MODES)}, not {c.mode!r}")
        if c.mode != "off" and not (c.path or c.object):
            raise ValueError("[vision_cache] needs a path or an object to record to or replay from")
        return c


# -- features ---------------------------------------------------------------
def dhash(im: Image.Image, w: int, h: int) -> int:
    """Difference hash: each bit says whether a pixel is brighter than its right neighbour, on a (w+1) x h grey."""
    px = im.convert("L").resize((w + 1, h), Image.BILINEAR).tobytes()
    bits = 0
    for y in range(h):
        row = px[y * (w + 1):(y + 1) * (w + 1)]
        for x in range(w):
            bits = (bits << 1) | (row[x] > row[x + 1])
    return bits


def features(jpeg: bytes, bbox: list[float]) -> dict:
    """What a recording is matched on: the box, a hash of the box's contents and a hash of the frame."""
    im = Image.open(io.BytesIO(jpeg))
    im.draft("L", (320, 180))   # JPEG: decode small, it's only hashed
    im = im.convert("L")
    w, h = im.size
    x0, y0, x1, y1 = bbox
    box = (int(max(0, x0) * w), int(max(0, y0) * h), max(int(min(1, x1) * w), int(max(0, x0) * w) + 2),
           max(int(min(1, y1) * h), int(max(0, y0) * h) + 2))
    return {"bbox": [round(float(x), 4) for x in bbox], "crop": f"{dhash(im.crop(box), 8, 8):016x}",
            "frame": f"{dhash(im, 16, 16):064x}"}


def hamming(a: str, b: str) -> float:
    """Bits that differ between two hex hashes, as a fraction of the hash's length."""
    return bin(int(a, 16) ^ int(b, 16)).count("1") / (len(a) * 4)


def iou(a: list[float], b: list[float]) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def centre_dist(a: list[float], b: list[float]) -> float:
    return (((a[0] + a[2]) - (b[0] + b[2])) ** 2 + ((a[1] + a[3]) - (b[1] + b[3])) ** 2) ** 0.5 / 2


def residual(t: float, t_rec: float, loop_s: float) -> float:
    """Seconds between two event times' positions in a loop of ``loop_s``, in -loop_s/2 .. loop_s/2."""
    return (t - t_rec + loop_s / 2) % loop_s - loop_s / 2


PHASE_S = 20.0    # a phase difference this large (or more) counts as a different moment
DIST = 0.15       # so does a box centre this far away (fraction of the frame)


def score(f: dict, e: dict, phase_s: float | None = None) -> float:
    """How far a recording is from this detection: 0 is the same moment, place and contents; ``near`` (0.25) is
    about 2 s and a little apart; 0.6 and up is a different moment.

    With the loop position (``phase_s``: seconds between the two in the loop, drift taken off) it decides most, then
    where the box is, then what is in it. Without it, where the box is, what is in it and the whole frame."""
    d = min(1.0, centre_dist(f["bbox"], e["bbox"]) / DIST)
    crop = hamming(f["crop"], e["crop"])
    if phase_s is not None:
        return 0.5 * min(1.0, abs(phase_s) / PHASE_S) + 0.3 * d + 0.2 * crop
    return 0.45 * d + 0.35 * crop + 0.2 * hamming(f["frame"], e["frame"])


def epoch(ts: str | float | None) -> float | None:
    if ts is None or isinstance(ts, (int, float)):
        return ts
    try:
        return dt.datetime.fromisoformat(ts).timestamp()
    except ValueError:
        return None


@dataclass
class Phase:
    """One camera's loop drift: how far its loop has moved since it was recorded (s). Every close match corrects it
    a little; when ``AGREE`` clear visual matches in a row (same place, same contents) agree on a different offset,
    the stream server restarted the feed and the drift jumps there."""
    drift: float = 0.0
    recent: list[float] = field(default_factory=list)
    AGREE = 3

    def note(self, res: float, close_phase: bool, clear_visual: bool, loop_s: float) -> None:
        if close_phase:
            self.drift += 0.3 * residual(res, self.drift, loop_s)   # follow the slow drift
            self.recent.clear()
            return
        if not clear_visual:
            return
        self.recent = (self.recent + [res])[-self.AGREE:]
        if len(self.recent) == self.AGREE:
            ref = self.recent[-1]
            if all(abs(residual(r, ref, loop_s)) < 1.5 for r in self.recent):
                self.drift = ref
                self.recent.clear()


def prompt_key(claim: vision.Claim) -> str:
    """The question the model was asked, apart from the picture: the system prompt, the watch phrases, the subjects."""
    parts = [vision.SYSTEM, *sorted(vision.phrases(claim)), *sorted(s["name"] for s in claim.subjects)]
    return hashlib.sha1("\x1f".join(parts).encode()).hexdigest()[:12]


# -- verdicts in and out ----------------------------------------------------
def entry(camera: str, family: str, prompt: str, feats: dict, v: vision.Verdict, event_id: str = "",
          ts: str = "") -> dict:
    return {"schema": SCHEMA, "camera": camera, "family": family, "prompt": prompt, "ts": ts, **feats,
            "verdict": {"real": v.real, "label": v.label, "people": v.people, "others": v.others,
                        "confidence": v.confidence, "description": v.description, "detail": v.detail,
                        "subject": v.subject, "matches": v.matches},
            "model": v.model, "cost": round(v.cost, 6), "event_id": event_id,
            "recorded_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}


def verdict_from(e: dict, claim: vision.Claim, kind: str, distance: float) -> vision.Verdict:
    """A recorded answer as a Verdict for this claim: rule answers are worked out again from the phrases it saw,
    under today's rule names. ``cached`` says it was replayed (and how close the match was); it costs nothing."""
    d = e["verdict"]
    seen = set(d.get("matches") or [])
    v = vision.Verdict(e.get("model") or "replay", True, real=bool(d.get("real")), label=d.get("label") or "none",
                       people=int(d.get("people") or 0), others=d.get("others") or {},
                       confidence=float(d.get("confidence") or 0), description=d.get("description") or "",
                       detail=d.get("detail") or "", subject=d.get("subject"))
    v.matches = [w for w in vision.phrases(claim) if w in seen]
    v.answers = {name: " ".join(str(q).split()) in seen for name, q in claim.questions.items()}
    v.cached = {"source": "replay", "match": kind, "distance": round(distance, 3), "of": e.get("event_id") or None,
                "recorded_at": e.get("recorded_at")}
    return v


@dataclass
class VisionCache:
    cfg: CacheConfig
    entries: dict[tuple[str, str, str], list[dict]] = field(default_factory=dict)
    spent: float = 0.0          # what the recordings cost (record mode's cap counts this)
    count: int = 0
    phases: dict[str, Phase] = field(default_factory=dict)

    @property
    def mode(self) -> str:
        return self.cfg.mode

    def load_lines(self, lines) -> int:
        n = 0
        for line in lines:
            line = line.strip() if isinstance(line, str) else line.decode().strip()
            if not line:
                continue
            try:
                e = json.loads(line)
                if e.get("schema") != SCHEMA:
                    continue
                self._add(e)
                n += 1
            except (ValueError, KeyError, TypeError):
                continue
        return n

    def load_file(self) -> int:
        if not self.cfg.path or not os.path.exists(self.cfg.path):
            return 0
        with open(self.cfg.path, encoding="utf-8") as f:
            return self.load_lines(f)

    def _add(self, e: dict) -> None:
        self.entries.setdefault((e["camera"], e["family"], e["prompt"]), []).append(e)
        self.spent += float(e.get("cost") or 0)
        self.count += 1

    def add(self, e: dict) -> None:
        self._add(e)
        if self.cfg.path:
            os.makedirs(os.path.dirname(self.cfg.path) or ".", exist_ok=True)
            with open(self.cfg.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(e, separators=(",", ":")) + "\n")

    def dump(self) -> bytes:
        return b"".join(json.dumps(e, separators=(",", ":")).encode() + b"\n"
                        for es in self.entries.values() for e in es)

    def over_budget(self) -> bool:
        return self.spent >= self.cfg.max_usd

    def nearest(self, camera: str, family: str, prompt: str, feats: dict, ts=None) -> tuple[dict | None, float]:
        loop_s = self.cfg.loops.get(camera)
        t = epoch(ts) if loop_s else None
        ph = self.phases.setdefault(camera, Phase()) if t is not None else None
        best, best_s, best_res, clear = None, 9.0, None, None
        for e in self.entries.get((camera, family, prompt), ()):
            te = epoch(e.get("ts")) if t is not None else None
            res = residual(t, te, loop_s) if te is not None else None
            s = score(feats, e, None if res is None else residual(res, ph.drift, loop_s))
            if s < best_s:
                best, best_s, best_res = e, s, res
            if res is not None and centre_dist(feats["bbox"], e["bbox"]) < 0.03 and hamming(feats["crop"], e["crop"]) <= 0.2:
                if clear is None or abs(residual(res, ph.drift, loop_s)) < abs(residual(clear, ph.drift, loop_s)):
                    clear = res
        if ph is not None and best_res is not None:
            close = abs(residual(best_res, ph.drift, loop_s)) < 2.0 and best_s <= self.cfg.near
            ph.note(best_res if close else (clear if clear is not None else 0.0), close, clear is not None, loop_s)
        return best, best_s

    def lookup(self, camera: str, family: str, prompt: str, feats: dict, ts=None) -> tuple[dict | None, str, float]:
        """The recording that answers this detection (``ts``: the event's time, for its loop position), and ``hit``
        (within ``near``) or ``nearest`` (within the looser ``loose``); (None, "miss", distance) when there's none."""
        e, s = self.nearest(camera, family, prompt, feats, ts)
        if e is not None and s <= self.cfg.near:
            return e, "hit", s
        if e is not None and self.cfg.loose and s <= self.cfg.loose:
            return e, "nearest", s
        return None, "miss", s


async def object_digest(js, ref: str) -> str | None:
    """The stored object's digest (changes with every upload), or None when it isn't there."""
    bucket, _, name = ref.partition("/")
    try:
        return (await (await js.object_store(bucket)).get_info(name or "cache.jsonl")).digest
    except Exception:  # noqa: BLE001
        return None


async def load_object(js, ref: str) -> bytes | None:
    """``bucket/name`` from the NATS object store, or None when it isn't there."""
    bucket, _, name = ref.partition("/")
    try:
        obs = await js.object_store(bucket)
        return (await obs.get(name or "cache.jsonl")).data
    except Exception as ex:  # noqa: BLE001  no bucket or object yet
        log.warning("vision cache %s: %s", ref, type(ex).__name__)
        return None


async def save_object(js, ref: str, data: bytes) -> None:
    bucket, _, name = ref.partition("/")
    try:
        obs = await js.object_store(bucket)
    except Exception:  # noqa: BLE001
        obs = await js.create_object_store(bucket, description="cvkit-verify recorded vision verdicts (replay)")
    await obs.put(name or "cache.jsonl", data)


def main() -> None:
    """``python -m cvkit_verify.replay put|get <nats url> <bucket/name>``: copy a recording (stdin/stdout) to or from the
    NATS object store, e.g. through ``kubectl exec -i`` into a pod that can reach NATS."""
    import argparse
    import asyncio
    import sys

    import nats

    ap = argparse.ArgumentParser(prog="python -m cvkit_verify.replay")
    ap.add_argument("op", choices=("put", "get", "stats"))
    ap.add_argument("nats_url")
    ap.add_argument("object", help="bucket/name")
    a = ap.parse_args()

    async def run():
        nc = await nats.connect(a.nats_url)
        js = nc.jetstream()
        if a.op == "put":
            data = sys.stdin.buffer.read()
            c = VisionCache(CacheConfig())
            n = c.load_lines(data.splitlines())
            await save_object(js, a.object, c.dump())
            print(f"{n} recording(s), ${c.spent:.4f}, -> {a.object}", file=sys.stderr)
        else:
            data = await load_object(js, a.object) or b""
            if a.op == "get":
                sys.stdout.buffer.write(data)
            else:
                c = VisionCache(CacheConfig())
                c.load_lines(data.splitlines())
                print(json.dumps({"recordings": c.count, "cost": round(c.spent, 4), "keys": len(c.entries)}))
        await nc.close()

    asyncio.run(run())


if __name__ == "__main__":
    main()
