"""Record vision verdicts and replay them: a model's answers for looped footage, without the model.

The public demo replays the same recordings in a loop, so the vision model would be asked the same question about
the same picture once a loop, forever. ``vision_cache`` in the verify config records each answer once (``record``)
and then answers from the recording (``replay``), so the demo shows real verdicts and never calls the model:

  [vision_cache]
  mode = "replay"                      # off (default) | record | replay
  path = "/data/vision-cache.jsonl"    # one JSON line per recorded verdict
  object = "cvkit_vision_cache/cache.jsonl"   # or: a NATS object store bucket/name (read at start; record writes both)
  max_usd = 1.0                        # record: stop calling the model once the recording has cost this much
  near = 0.30                          # match score for a hit (lower is closer; see ``score``)
  loose = 0.55                         # optional looser score for a "nearest" answer from the same camera; 0 = off

The events carry no playback position (no PTS or file offset, and mediamtx restarts a loop whenever its ffmpeg
does), and the detector samples a frame or two apart on each pass, so an exact match never happens. A recorded
verdict is found by its nearest neighbour instead, among the recordings of the same camera, label family and prompt:

  - where the box is (intersection over union of the two boxes),
  - what is in it (a 64-bit difference hash of the box, grey, 9x8),
  - what the whole frame looks like (a 256-bit difference hash, grey, 17x16), which tells apart two passes of
    different objects through the same spot.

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
    near: float = 0.30
    loose: float = 0.0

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


def score(f: dict, e: dict) -> float:
    """How far a recording is from this detection: 0 is the same box, contents and frame; about 0.5 and up is a
    different moment. Box overlap counts most (a looped object is at the same place), then the box's contents."""
    return 0.45 * (1 - iou(f["bbox"], e["bbox"])) + 0.35 * hamming(f["crop"], e["crop"]) + 0.20 * hamming(f["frame"], e["frame"])


def prompt_key(claim: vision.Claim) -> str:
    """The question the model was asked, apart from the picture: the system prompt, the watch phrases, the subjects."""
    parts = [vision.SYSTEM, *sorted(vision.phrases(claim)), *sorted(s["name"] for s in claim.subjects)]
    return hashlib.sha1("\x1f".join(parts).encode()).hexdigest()[:12]


# -- verdicts in and out ----------------------------------------------------
def entry(camera: str, family: str, prompt: str, feats: dict, v: vision.Verdict, event_id: str = "") -> dict:
    return {"schema": SCHEMA, "camera": camera, "family": family, "prompt": prompt, **feats,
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

    def nearest(self, camera: str, family: str, prompt: str, feats: dict) -> tuple[dict | None, float]:
        best, best_s = None, 9.0
        for e in self.entries.get((camera, family, prompt), ()):
            s = score(feats, e)
            if s < best_s:
                best, best_s = e, s
        return best, best_s

    def lookup(self, camera: str, family: str, prompt: str, feats: dict) -> tuple[dict | None, str, float]:
        """The recording that answers this detection, and ``hit`` (within ``near``) or ``nearest`` (within the
        looser ``loose``); (None, "miss", distance) when there's none."""
        e, s = self.nearest(camera, family, prompt, feats)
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
