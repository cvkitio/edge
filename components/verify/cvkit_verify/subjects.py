"""Known subjects: the people, animals and vehicles that belong at a site, so alerts can tell them apart.

Tag an event in the console with "This is ..." and the box's crop is kept as a reference picture of that subject.
cvkit-verify sends a site's references for the detected family (person, animal, vehicle) with each cloud check and
asks the vision model which known subject, if any, it is looking at. Rules can then say ``subjects = ["Bella"]``
(only her) or ``unknown_only = true`` (anyone or anything that isn't known: a stranger, someone else's dog).

A subject can also be a regular that should never alert: your own car, a neighbour's car parked there every day,
a staff member. Set ``ignore`` and alert rules skip it (unless a rule names it in ``subjects``), which also stops a
parked car the detector keeps firing on. The owner can draw the box by hand on the event's snapshot instead of
using the detector's box (``ref_crop`` with ``margin`` 0.04 then), and add more pictures from other events: the
same person by day and by night, the car from another camera.

This is identification by comparison, done by the same vision model call that verifies the detection: no face
templates or embeddings are stored, only a few small crops the owner chose. It is as good as the model's eye on
small, often fisheye pictures, so treat a named subject as "probably" and keep person rules on for unknowns.

Stored in NATS KV ``cvkit_subjects``, one key per subject (``<site>.<slug>``):

  {"site": "home", "name": "Bella", "kind": "animal", "description": "black labrador, red collar", "ignore": false,
   "refs": [{"event_id": "...", "at": "...", "jpeg_b64": "..."}, ...]}       # newest last, at most MAX_REFS

Each reference is a ~256 px JPEG of the box, so a subject is a few tens of kB.
"""

from __future__ import annotations

import base64
import datetime as dt
import io
import json
import re

BUCKET = "cvkit_subjects"
KINDS = ("person", "animal", "vehicle", "bicycle")
MAX_REFS = 4             # reference pictures kept per subject (oldest dropped)
MAX_PER_CHECK = 6        # subjects sent with one verification call (the most recently tagged first)
REFS_PER_CHECK = 2       # and each one's newest pictures: every picture adds input tokens to the call
REF_PX = 256


def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48]
    return s or "subject"


def key(site: str, name: str) -> str:
    return f"{site}.{slug(name)}"


def clean(doc: dict) -> dict:
    """A subject from untrusted input (the console). Raises ValueError when it doesn't make sense."""
    name = " ".join(str(doc.get("name", "")).split())[:60]
    if not name:
        raise ValueError("a subject needs a name")
    kind = str(doc.get("kind", "person")).lower().strip()
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    site = str(doc.get("site", ""))
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", site):
        raise ValueError("bad site")
    refs = [r for r in (doc.get("refs") or []) if isinstance(r, dict) and r.get("jpeg_b64")][-MAX_REFS:]
    return {"site": site, "name": name, "kind": kind,
            "description": " ".join(str(doc.get("description", "")).split())[:200],
            "ignore": doc.get("ignore") is True, "refs": refs}


def clean_bbox(b) -> list[float]:
    """A box drawn in the console (fractions of the frame, x0 y0 x1 y1); raises ValueError when it isn't one."""
    if not isinstance(b, (list, tuple)) or len(b) != 4:
        raise ValueError("bbox must be [x0, y0, x1, y1]")
    try:
        x0, y0, x1, y1 = (min(1.0, max(0.0, float(v))) for v in b)
    except (TypeError, ValueError):
        raise ValueError("bbox must be numbers") from None
    x0, x1 = sorted((x0, x1))
    y0, y1 = sorted((y0, y1))
    if x1 - x0 < 0.01 or y1 - y0 < 0.01:
        raise ValueError("the box is too small: drag around the whole person or vehicle")
    return [x0, y0, x1, y1]


def ref_crop(jpeg: bytes, bbox: list[float], px: int = REF_PX, margin: float = 0.15) -> bytes:
    """The box plus a small margin, longest side ``px``: what the subject looks like on this camera. Cropped from the
    snapshot as stored (the camera's full snapshot resolution), never from a thumbnail."""
    from PIL import Image
    im = Image.open(io.BytesIO(jpeg)).convert("RGB")
    w, h = im.size
    x0, y0, x1, y1 = bbox
    mx, my = (x1 - x0) * margin, (y1 - y0) * margin
    box = (max(0, int((x0 - mx) * w)), max(0, int((y0 - my) * h)), min(w, int((x1 + mx) * w)), min(h, int((y1 + my) * h)))
    c = im.crop(box)
    c.thumbnail((px, px), Image.LANCZOS)
    buf = io.BytesIO()
    c.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def frame_crop(jpeg: bytes, px: int = REF_PX) -> bytes:
    """A crop the console cut from a paused frame of the clip (the owner's box on the frame that shows them best):
    checked to be a picture, then sized like the snapshot crops. Raises ValueError when it isn't a usable picture."""
    from PIL import Image
    try:
        im = Image.open(io.BytesIO(jpeg))
        if im.format not in ("JPEG", "PNG") or im.width * im.height > 4096 * 4096:
            raise ValueError
        im = im.convert("RGB")
    except Exception:  # noqa: BLE001  PIL raises many kinds on bad input
        raise ValueError("the frame crop isn't a JPEG or PNG picture") from None
    if min(im.size) < 8:
        raise ValueError("the box is too small: drag around the whole person or vehicle")
    im.thumbnail((px, px), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def add_ref(doc: dict, event_id: str, crop: bytes, frame_s: float | None = None) -> dict:
    """One picture per event, or per frame of its clip (``frame_s``, seconds into the clip): saving the same one
    again replaces it."""
    refs = [r for r in doc.get("refs", []) if (r.get("event_id"), r.get("frame_s")) != (event_id, frame_s)]
    ref = {"event_id": event_id, "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
           "jpeg_b64": base64.b64encode(crop).decode()}
    if frame_s is not None:
        ref["frame_s"] = frame_s
    refs.append(ref)
    doc["refs"] = refs[-MAX_REFS:]
    return doc


def public(doc: dict) -> dict:
    """For listings: everything but the pictures (those come from their own endpoint)."""
    return {**{k: v for k, v in doc.items() if k != "refs"},
            "refs": [{"event_id": r.get("event_id"), "at": r.get("at"), **({"frame_s": r["frame_s"]} if "frame_s" in r else {})}
                     for r in doc.get("refs", [])]}


def for_check(subjects: list[dict], site: str, family: str) -> list[dict]:
    """The subjects worth sending with a check of ``family`` at ``site``: same site and kind, with a picture. Don't-alert
    subjects first (a whitelist that drops out of the call would start alerting), then the most recently tagged."""
    out = [s for s in subjects if s.get("site") == site and s.get("kind") == family and s.get("refs")]
    out.sort(key=lambda s: s["refs"][-1].get("at", ""), reverse=True)
    out.sort(key=lambda s: not s.get("ignore"))
    return out[:MAX_PER_CHECK]


def ignored(subjects: list[dict], site: str) -> set[str]:
    """Lower-case names of the site's don't-alert subjects."""
    return {s["name"].lower() for s in subjects if s.get("site") == site and s.get("ignore")}


async def bucket(js):
    try:
        return await js.key_value(BUCKET)
    except Exception:  # noqa: BLE001  first use
        return await js.create_key_value(bucket=BUCKET, history=3, description="cvkit known subjects")


async def load_all(kv) -> list[dict]:
    try:
        keys = await kv.keys()
    except Exception:  # noqa: BLE001  empty bucket
        return []
    out = []
    for k in keys:
        try:
            out.append(json.loads((await kv.get(k)).value))
        except Exception:  # noqa: BLE001  deleted between keys() and get()
            pass
    return out
