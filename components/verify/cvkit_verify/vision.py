"""Ask a vision model whether Tier 1 detections are real (OpenRouter, OpenAI-compatible API).

Two ways to ask:

- One box (``verify``): the snapshot (the detector's box is drawn on it) plus a zoomed crop around the box, which is
  what lets a model judge a person 30 m away in a 960 px fisheye frame. The monthly benchmark uses this, so it
  measures exactly what the one-box service path sends.
- Every box of a window at once (``verify_multi``): per camera, one frame with all that camera's boxes drawn on it,
  numbered 1..N, plus one sheet of zoomed crops tagged with the same numbers (each from its own event's snapshot).
  The model answers per box, so each event gets its own verdict for the price of one call.
"""

from __future__ import annotations

import base64
import io
import json
import re
import time
from dataclasses import asdict, dataclass, field

import requests
from PIL import Image, ImageDraw, ImageFont

API = "https://openrouter.ai/api/v1/chat/completions"
LABELS = ("person", "vehicle", "bicycle", "animal", "none")
# YOLO/COCO classes -> the families the verifier answers in.
FAMILY = {"person": "person", "car": "vehicle", "truck": "vehicle", "bus": "vehicle", "motorcycle": "vehicle",
          "bicycle": "bicycle", "dog": "animal", "cat": "animal", "bird": "animal", "horse": "animal"}
OTHER_FAMILIES = ("person", "vehicle", "bicycle", "animal")   # what "others" counts outside the box

SYSTEM = """You check detections from a security camera's on-device object detector before anyone is alerted.

You get two images: the full camera frame with the detector's box drawn on it (yellow, labelled with the class
and score), and a zoomed crop around that box. Decide whether the box really contains the claimed kind of object.

- Families: person; vehicle (car, truck, bus, van, forklift, motorcycle); bicycle; animal.
- "real" is true when the box holds a real object of the claimed family, even if the exact type differs
  (a truck labelled "car" is real). A person riding a bicycle makes both "person" and "bicycle" real.
- Cameras are fisheye and objects can be small and far away; look at the crop.
- Common false alarms: hi-vis clothing on a hook, ladders, fire extinguishers, bins, tanks, pallets, signs,
  shadows, reflections and screens.
- "label" is what is mainly inside the box: person, vehicle, bicycle, animal or none.
- "people" counts the people visible anywhere in the full frame.
- "others" counts what else is visible anywhere in the FULL frame apart from the object in the box, by family
  (animal, vehicle, bicycle, person), with "kinds" naming them briefly (e.g. "2 dogs", "1 parked car").
  Use 0 and an empty list when there is nothing else. "real" and "label" are still about the box only.
- "description" is one short sentence covering everything notable in the frame, not just the box
  (e.g. "A person in blue stands by the fence with two dogs").

Return ONLY JSON:
{"real": true|false, "label": "person|vehicle|bicycle|animal|none", "people": <int>,
 "others": {"animal": <int>, "vehicle": <int>, "bicycle": <int>, "person": <int>, "kinds": ["<short>", ...]},
 "confidence": <0..1>, "description": "<one short sentence on everything happening in the frame>"}"""


@dataclass
class Claim:
    label: str
    confidence: float
    bbox: list[float]  # normalised x0, y0, x1, y1
    camera: str = ""
    # Watch phrases from the alert rules (rule name -> what to look for, in plain words) and the site's known
    # subjects of this family ({"name", "description", "refs": [jpeg bytes]}), answered in the same call.
    questions: dict[str, str] = field(default_factory=dict)
    subjects: list[dict] = field(default_factory=list)


@dataclass
class Verdict:
    model: str
    ok: bool                    # a valid answer came back
    real: bool = False
    label: str = "none"
    people: int = 0
    # what else is in the full frame outside the box: {"animal": 2, "kinds": ["2 dogs"]}; only non-zero families
    others: dict = field(default_factory=dict)
    confidence: float = 0.0
    description: str = ""
    cost: float = 0.0           # USD, as charged by OpenRouter
    seconds: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    error: str = ""
    answers: dict[str, bool] = field(default_factory=dict)   # rule name -> did the model see its watch_for
    matches: list[str] = field(default_factory=list)         # the watch phrases it saw
    subject: str | None = None                                 # the known subject it recognised, if any
    detail: str = ""                                           # the specific kind it saw ("forest raven", "possum")
    raw: str = field(default="", repr=False)
    fallback_from: str | None = field(default=None, repr=False)   # set when the fallback model answered
    cached: dict | None = field(default=None, repr=False)          # replayed from a recording (replay.py), not asked

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("raw")
        d.pop("cached")
        return d


def crop(jpeg: bytes, bbox: list[float], out: int = 448) -> bytes:
    """A square crop around the box, 2.5x its size (at least 15% of the frame), scaled to ``out`` px."""
    im = Image.open(io.BytesIO(jpeg)).convert("RGB")
    w, h = im.size
    x0, y0, x1, y1 = bbox
    cx, cy = (x0 + x1) / 2 * w, (y0 + y1) / 2 * h
    s = max((x1 - x0) * w, (y1 - y0) * h) * 2.5
    s = max(s, 0.15 * max(w, h))
    box = (int(cx - s / 2), int(cy - s / 2), int(cx + s / 2), int(cy + s / 2))
    c = im.crop(box).resize((out, out), Image.LANCZOS)
    buf = io.BytesIO()
    c.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def _data_url(jpeg: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()


def _wid(i: int) -> str:
    return f"w{i + 1}"


def phrases(claim: Claim) -> list[str]:
    """The distinct watch phrases of the claim's rules, in rule order (two rules with one phrase ask it once)."""
    return list(dict.fromkeys(" ".join(q.split()) for q in claim.questions.values() if q and q.strip()))


def extras(claim: Claim, first_ref: int = 3, multi: bool = False) -> tuple[str, list[dict]]:
    """The prompt text and reference images for the rules' watch phrases and the known subjects, if any.

    Kept short on purpose: it rides on every check of a camera the rules cover, so each phrase is one line and the
    model answers with ids ("w1"), not the phrases. ``multi``: worded for every numbered box, answered per box;
    ``first_ref``: the image number of the first reference picture."""
    text, images = [], []
    ws = phrases(claim)
    box = "each box" if multi else "the box"
    if ws:
        text.append(f'Watch list: which of these does the picture show, in or right around {box}? Put their ids in '
                    + ('that box\'s "matches"' if multi else '"matches"')
                    + ' (only what you can actually see; [] if none), not in the description.')
        text += [f"- {_wid(i)}: {w}" for i, w in enumerate(ws)]
    if claim.subjects:
        start = f"after image {first_ref - 1}" if not multi else f"from image {first_ref} on"
        text.append(f"These are known subjects at this site. The pictures {start} show them, in this "
                    f"order. If the main object in {box} is one of them, put that exact name in "
                    + ('that box\'s "subject"' if multi else '"subject"')
                    + "; if it is not, or you can't tell, put null. Only name one when it clearly looks the same.")
        n = first_ref
        for s in claim.subjects:
            refs = s.get("refs") or []
            where = f"image{'s' if len(refs) > 1 else ''} {', '.join(str(n + k) for k in range(len(refs)))}"
            text.append(f'- "{s["name"]}"' + (f" ({s['description']})" if s.get("description") else "") + f": {where}")
            images += [{"type": "image_url", "image_url": {"url": _data_url(r)}} for r in refs]
            n += len(refs)
    if text:
        text.append(("Add to each box" if multi else "Add to the JSON")
                    + ': "detail": "<the specific kind you see, e.g. forest raven, possum, white van>"'
                    + (', "matches": ["w1", ...]' if ws else "")
                    + (', "subject": "<name>"|null' if claim.subjects else "") + ".")
    return "\n".join(text), images


def messages(jpeg: bytes, claim: Claim) -> list[dict]:
    text = (f"Camera {claim.camera or 'unknown'}. The detector says: {claim.label} "
            f"(score {claim.confidence:.2f}) at box x0={claim.bbox[0]:.3f} y0={claim.bbox[1]:.3f} "
            f"x1={claim.bbox[2]:.3f} y1={claim.bbox[3]:.3f} (fractions of the frame). "
            "Image 1 is the full frame, image 2 the zoomed crop.")
    more, refs = extras(claim)
    if more:
        text += "\n\n" + more
    return [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": [
            {"type": "text", "text": text},
            {"type": "image_url", "image_url": {"url": _data_url(jpeg)}},
            {"type": "image_url", "image_url": {"url": _data_url(crop(jpeg, claim.bbox))}},
            *refs,
        ]},
    ]


def parse_others(raw) -> dict:
    """The model's "others" answer, cleaned: non-zero family counts plus up to 8 short kinds. Never raises."""
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for k, n in raw.items():
        k = str(k).lower().strip()
        k = "person" if k == "people" else k if (k in FAMILY or k in OTHER_FAMILIES) else k.removesuffix("s")
        fam = FAMILY.get(k, k)
        if fam not in OTHER_FAMILIES or isinstance(n, bool):
            continue
        try:
            n = int(n)
        except (ValueError, TypeError):
            continue
        if n > 0:
            out[fam] = out.get(fam, 0) + min(n, 99)
    kinds = raw.get("kinds")
    if isinstance(kinds, str):
        kinds = [kinds]
    if isinstance(kinds, list):
        kinds = [str(x).strip()[:40] for x in kinds if isinstance(x, (str, int, float)) and str(x).strip()][:8]
        if kinds:
            out["kinds"] = kinds
    return out


def others_text(others: dict | None) -> str:
    """"2 dogs, 1 parked car" from the kinds, else from the counts ("2 animals"); "" when nothing else is there."""
    if not others:
        return ""
    if others.get("kinds"):
        return ", ".join(others["kinds"])
    return ", ".join(f"{n} {f}{'s' if n != 1 else ''}" for f, n in others.items() if f in OTHER_FAMILIES)


def _box_verdict(model: str, d: dict, claim: Claim | None, raw: str = "") -> Verdict:
    """A Verdict from one answer object (the whole answer in one-box mode, one entry of "boxes" in multi-box mode).
    Raises ValueError/TypeError on values that aren't what was asked."""
    label = str(d.get("label", "none")).lower().strip()
    label = FAMILY.get(label, label)
    if label not in LABELS:
        label = "none"
    real = d.get("real")
    if isinstance(real, str):
        real = real.strip().lower() in ("true", "yes", "1")
    v = Verdict(model, True, real=bool(real), label=label, people=int(d.get("people") or 0),
                others=parse_others(d.get("others")),
                confidence=float(d.get("confidence") or 0), description=str(d.get("description", ""))[:300],
                detail=str(d.get("detail") or "")[:80], raw=raw)
    if claim is not None:
        ws = phrases(claim)
        got = d.get("matches")
        got = [got] if isinstance(got, str) else got if isinstance(got, list) else []
        seen = set()
        for g in got:   # ids as asked; the phrase itself (or "W1") from a model that ignored that
            g = " ".join(str(g).split()).lower()
            for i, w in enumerate(ws):
                if g in (_wid(i), w.lower()):
                    seen.add(w)
        v.matches = [w for w in ws if w in seen]
        for name, q in claim.questions.items():
            v.answers[name] = " ".join(str(q).split()) in seen
        subj = d.get("subject")
        known = {s["name"].lower(): s["name"] for s in claim.subjects}
        v.subject = known.get(str(subj).strip().lower()) if isinstance(subj, str) else None
    return v


def _json(text: str):
    """The answer's JSON object: from the first "{" to the last "}", else the first complete object (a model that
    writes the object twice, or adds a second one or notes in braces after it). Raises ValueError when neither parses."""
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except ValueError:
        return json.JSONDecoder().raw_decode(m.group(0))[0]


def parse(model: str, text: str, claim: Claim | None = None) -> Verdict:
    try:
        d = _json(text)
    except ValueError as ex:
        return Verdict(model, False, error=f"bad JSON: {ex}", raw=text)
    if d is None:
        return Verdict(model, False, error="no JSON in answer", raw=text or "")
    try:
        if not isinstance(d, dict):
            raise TypeError("not an object")
        return _box_verdict(model, d, claim, text)
    except (ValueError, TypeError) as ex:
        return Verdict(model, False, error=f"bad JSON: {ex}", raw=text)


def _post(key: str, model: str, msgs: list[dict], timeout: float, max_tokens: int,
          session: requests.Session | None, extra: dict | None = None) -> tuple[str | None, dict, float, str]:
    """One chat completion: (answer text or None, usage, seconds, error). Never raises. ``extra``: more body fields
    (OpenRouter ``reasoning``, ``provider``)."""
    body = {"model": model, "messages": msgs, "max_tokens": max_tokens, "temperature": 0, "usage": {"include": True},
            **(extra or {})}
    t0 = time.monotonic()
    try:
        r = (session or requests).post(API, json=body, timeout=timeout, headers={
            "Authorization": f"Bearer {key}", "X-Title": "cvkit-verify",
            "HTTP-Referer": "https://github.com/cvkitio/edge"})
        secs = time.monotonic() - t0
        if r.status_code != 200:
            return None, {}, secs, f"HTTP {r.status_code}: {r.text[:200]}"
        j = r.json()
        if "error" in j:
            return None, {}, secs, str(j["error"])[:200]
        return j["choices"][0]["message"].get("content") or "", j.get("usage") or {}, secs, ""
    except (requests.RequestException, ValueError, KeyError, IndexError) as ex:
        return None, {}, time.monotonic() - t0, f"{type(ex).__name__}: {ex}"[:200]


def verify(key: str, model: str, jpeg: bytes, claim: Claim, timeout: float = 60, max_tokens: int = 4000,
           session: requests.Session | None = None) -> Verdict:
    """One verification call. Never raises: failures come back as ok=False with ``error`` set."""
    text, u, secs, err = _post(key, model, messages(jpeg, claim), timeout, max_tokens, session)
    if text is None:
        return Verdict(model, False, seconds=secs, error=err)
    v = parse(model, text, claim)
    v.cost = float(u.get("cost") or 0)
    v.tokens_in, v.tokens_out = int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)
    v.seconds = secs
    return v


# -- every box at once -----------------------------------------------------------------------------------------------

MAX_BOXES = 8          # per call; more events in a window take another call
APPROX_S = 1.5         # a box further than this in time from the frame it is drawn on is drawn dashed
BOX_RGB = (255, 0, 255)   # magenta: unlike the detector's own orange box, and rare in real scenes

SYSTEM_MULTI = """You check detections from security cameras' on-device object detector before anyone is alerted.

You get the full frame from each camera with every box the detector reported in the last few seconds drawn on it in
magenta, numbered 1..N (the number is in a tag at the box's corner), then ONE sheet of zoomed crops, one per box,
tagged with the same numbers. A crop is from the moment its box was detected; a box on a full frame may be from up to
a few seconds earlier or later (dashed boxes are more than 1.5 s apart), so a moving object can sit a little off its
box: trust the crop. A thin orange box with a class and score may also be on a frame: ignore it.

For EVERY numbered box decide whether it really contains the claimed kind of object.
- Families: person; vehicle (car, truck, bus, van, forklift, motorcycle); bicycle; animal.
- "real" is true when the box holds a real object of the claimed family, even if the exact type differs
  (a truck labelled "car" is real). A person riding a bicycle makes both "person" and "bicycle" real.
- Cameras are fisheye and objects can be small and far away; look at the crops.
- Common false alarms: hi-vis clothing on a hook, ladders, fire extinguishers, bins, tanks, pallets, signs,
  shadows, reflections and screens.
- "label" is what is mainly inside that box: person, vehicle, bicycle, animal or none.
- Per box, "description" is a few words about that object (e.g. "man in a blue jacket walking").
- "people" counts the people visible anywhere in the frames.
- "others" counts what is visible in the frames OUTSIDE every numbered box, by family, with "kinds" naming them
  briefly (e.g. "2 dogs", "1 parked car"). Use 0 and an empty list when there is nothing else.
- "description" (top level) is one short sentence covering everything notable in the frames.

Return ONLY JSON, one entry per box, every id from 1 to N:
{"boxes": [{"id": 1, "real": true|false, "label": "person|vehicle|bicycle|animal|none", "confidence": <0..1>,
            "description": "<few words>"}, ...],
 "people": <int>, "others": {"animal": <int>, "vehicle": <int>, "bicycle": <int>, "person": <int>, "kinds": [...]},
 "description": "<one short sentence>"}"""


@dataclass
class Box:
    """One event's box in a multi-box call."""
    key: str                  # the event id (only used by the caller)
    label: str
    confidence: float
    bbox: list[float]         # normalised x0, y0, x1, y1
    jpeg: bytes | None = None   # the event's own snapshot, for its crop (else the frame's)
    dt_s: float = 0.0         # seconds between this box and the frame it is drawn on


@dataclass
class Frame:
    camera: str
    jpeg: bytes               # the frame the boxes are drawn on (the camera's highest-scoring event's snapshot)
    boxes: list[Box]


@dataclass
class MultiVerdict:
    model: str
    ok: bool                  # a valid answer came back (some boxes may still be missing)
    boxes: dict[int, Verdict] = field(default_factory=dict)   # box number (1..N) -> its verdict
    people: int = 0
    others: dict = field(default_factory=dict)               # outside every box
    description: str = ""
    cost: float = 0.0
    seconds: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    error: str = ""
    raw: str = field(default="", repr=False)
    fallback_from: str | None = field(default=None, repr=False)


def _font(px: int):
    try:
        return ImageFont.load_default(size=px)
    except TypeError:   # Pillow without FreeType
        return ImageFont.load_default()


def _tag(dr: ImageDraw.ImageDraw, xy: tuple[int, int], text: str, px: int, bounds: tuple[int, int]) -> None:
    """A filled magenta tag with white text, kept inside the image."""
    f = _font(px)
    l_, t_, r_, b_ = dr.textbbox((0, 0), text, font=f)
    w, h = r_ - l_ + px // 2, b_ - t_ + px // 3
    x = min(max(0, xy[0]), bounds[0] - w)
    y = min(max(0, xy[1]), bounds[1] - h)
    dr.rectangle((x, y, x + w, y + h), fill=BOX_RGB, outline=(0, 0, 0))
    dr.text((x + px // 4 - l_, y + px // 6 - t_), text, font=f, fill=(255, 255, 255), stroke_width=1,
            stroke_fill=(0, 0, 0))


def _rect(dr: ImageDraw.ImageDraw, box: tuple[int, int, int, int], width: int, dashed: bool) -> None:
    x0, y0, x1, y1 = box
    if not dashed:
        for k in range(width):   # a black outline under the colour keeps it visible on magenta-ish scenes
            dr.rectangle((x0 - k, y0 - k, x1 + k, y1 + k), outline=BOX_RGB)
        dr.rectangle((x0 - width, y0 - width, x1 + width, y1 + width), outline=(0, 0, 0))
        return
    dash = max(6, width * 3)
    for (a, b) in (((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)), ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0))):
        length = max(abs(b[0] - a[0]), abs(b[1] - a[1]))
        for i in range(0, length, dash * 2):
            f0, f1 = i / max(length, 1), min(i + dash, length) / max(length, 1)
            dr.line((a[0] + (b[0] - a[0]) * f0, a[1] + (b[1] - a[1]) * f0,
                     a[0] + (b[0] - a[0]) * f1, a[1] + (b[1] - a[1]) * f1), fill=BOX_RGB, width=width)


def draw_boxes(jpeg: bytes, boxes: list[tuple[int, list[float], bool]]) -> bytes:
    """The frame with each (number, normalised bbox, dashed) drawn as a numbered magenta box."""
    im = Image.open(io.BytesIO(jpeg)).convert("RGB")
    w, h = im.size
    dr = ImageDraw.Draw(im)
    lw = max(2, round(w / 400))
    px = max(14, round(w / 40))
    for n, (x0, y0, x1, y1), dashed in boxes:
        b = (round(x0 * w), round(y0 * h), round(x1 * w), round(y1 * h))
        _rect(dr, b, lw, dashed)
    for n, (x0, y0, x1, y1), _ in boxes:   # tags last, so no box line crosses a number
        tx, ty = round(x0 * w), round(y0 * h) - px - px // 3 - lw
        if ty < 0:
            ty = round(y1 * h) + lw + 1   # no room above: under the box
        _tag(dr, (tx, ty), str(n), px, (w, h))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def sheet_layout(n: int) -> tuple[int, int, int]:
    """(columns, rows, tile px) for n crops; one crop is the one-box crop's 448 px."""
    if n <= 1:
        return 1, 1, 448
    if n == 2:
        return 2, 1, 384
    if n <= 4:
        return 2, 2, 320
    if n <= 6:
        return 3, 2, 288
    return 3, (n + 2) // 3, 256


def crop_sheet(items: list[tuple[int, bytes, list[float]]]) -> bytes:
    """One image of zoomed crops, each (number, source jpeg, bbox) with its box outlined and its number tagged."""
    cols, rows, t = sheet_layout(len(items))
    sheet = Image.new("RGB", (cols * t + (cols - 1) * 4, rows * t + (rows - 1) * 4), (255, 255, 255))
    px = max(16, t // 12)
    for i, (n, src, bbox) in enumerate(items):
        im = Image.open(io.BytesIO(src)).convert("RGB")
        w, h = im.size
        x0, y0, x1, y1 = bbox
        ImageDraw.Draw(im).rectangle((round(x0 * w), round(y0 * h), round(x1 * w), round(y1 * h)), outline=BOX_RGB,
                                     width=max(1, round(w / 640)))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=90)
        tile = Image.open(io.BytesIO(crop(buf.getvalue(), bbox, out=t)))
        x, y = (i % cols) * (t + 4), (i // cols) * (t + 4)
        sheet.paste(tile, (x, y))
        dr = ImageDraw.Draw(sheet)
        _tag(dr, (x + 2, y + 2), str(n), px, (x + t, y + t))
    buf = io.BytesIO()
    sheet.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def numbered(frames: list[Frame]) -> list[tuple[int, Frame, Box]]:
    """Every box with its number: frames in order, boxes in order within each."""
    out, n = [], 0
    for f in frames:
        for b in f.boxes:
            n += 1
            out.append((n, f, b))
    return out


def messages_multi(frames: list[Frame], claim: Claim | None = None) -> list[dict]:
    """``claim`` carries only the call's watch phrases and known subjects (its label and box are unused)."""
    boxes = numbered(frames)
    nf = len(frames)
    lines = [f"{'Images 1-' + str(nf) + ' are the full frames' if nf > 1 else 'Image 1 is the full frame'}, "
             f"image {nf + 1} the sheet of crops. The detector reported {len(boxes)} box{'es' if len(boxes) != 1 else ''}:"]
    for i, f in enumerate(frames):
        for n, ff, b in boxes:
            if ff is f:
                lines.append(f"- {n}: {b.label} (score {b.confidence:.2f}) on camera {f.camera or 'unknown'}"
                             + (f" (image {i + 1})" if nf > 1 else "")
                             + (f", {abs(b.dt_s):.1f} s from the frame (dashed)" if abs(b.dt_s) > APPROX_S else ""))
    text = "\n".join(lines)
    more, refs = extras(claim, first_ref=nf + 2, multi=True) if claim else ("", [])
    if more:
        text += "\n\n" + more
    content = [{"type": "text", "text": text}]
    for f in frames:
        drawn = [(n, b.bbox, abs(b.dt_s) > APPROX_S) for n, ff, b in boxes if ff is f]
        content.append({"type": "image_url", "image_url": {"url": _data_url(draw_boxes(f.jpeg, drawn))}})
    sheet = crop_sheet([(n, b.jpeg or f.jpeg, b.bbox) for n, f, b in boxes])
    content.append({"type": "image_url", "image_url": {"url": _data_url(sheet)}})
    content += refs
    return [{"role": "system", "content": SYSTEM_MULTI}, {"role": "user", "content": content}]


def _box_id(x) -> int | None:
    if isinstance(x, bool):
        return None
    if isinstance(x, (int, float)) and x == int(x):
        return int(x)
    if isinstance(x, str):
        m = re.fullmatch(r"\s*(?:box\s*)?#?\s*(\d+)\s*", x, re.I)
        return int(m.group(1)) if m else None
    return None


def parse_multi(model: str, text: str, n: int, claim: Claim | None = None) -> MultiVerdict:
    """The per-box answer for boxes 1..n. Never raises. Boxes the model skipped, numbered outside 1..n, or answered
    twice (the first answer counts) are simply absent from ``boxes``: the caller decides what to do with them.

    Also takes the shapes models drift into: "boxes" as an object keyed by number, entries without ids when there is
    exactly one per box (taken in order), and a plain one-box answer when there is only one box."""
    try:
        d = _json(text)
    except ValueError as ex:
        return MultiVerdict(model, False, error=f"bad JSON: {ex}", raw=text)
    if not isinstance(d, dict):
        return MultiVerdict(model, False, error="no JSON in answer", raw=text or "")
    mv = MultiVerdict(model, True, raw=text, description=str(d.get("description", ""))[:300],
                      others=parse_others(d.get("others")))
    try:
        mv.people = max(0, int(d.get("people") or 0))
    except (ValueError, TypeError):
        mv.people = 0
    raw = d.get("boxes")
    if raw is None and n == 1 and "real" in d:
        raw = [{**d, "id": 1}]
    entries: list[tuple[int | None, object]] = []
    if isinstance(raw, dict):
        entries = [(_box_id(k), e) for k, e in raw.items()]
    elif isinstance(raw, list):
        entries = [(_box_id(e.get("id", e.get("box"))) if isinstance(e, dict) else None, e) for e in raw]
        if len(raw) == n and all(i is None for i, _ in entries):
            entries = [(k + 1, e) for k, (_, e) in enumerate(entries)]
    for i, e in entries:
        if i is None or not 1 <= i <= n or i in mv.boxes or not isinstance(e, dict):
            continue
        try:
            v = _box_verdict(model, {**e, "people": e.get("people", mv.people)}, claim)
        except (ValueError, TypeError):
            try:   # a bad people count or confidence shouldn't lose the box's verdict
                v = _box_verdict(model, {**e, "people": mv.people, "confidence": 0}, claim)
            except (ValueError, TypeError):
                continue
        if not v.description:
            v.description = mv.description
        mv.boxes[i] = v
    if not mv.boxes:
        mv.ok, mv.error = False, "no box answered"
    return mv


def body_extra(reasoning: str = "", private: bool = False) -> dict:
    """OpenRouter body fields: ``reasoning`` "off" (no thinking: reasoning models answer in seconds, not tens of
    seconds), "low"/"medium"/"high", or "" for the model's default; ``private`` routes only to providers that neither
    keep nor train on the prompts (camera frames)."""
    out: dict = {}
    if reasoning == "off":
        out["reasoning"] = {"enabled": False}
    elif reasoning:
        out["reasoning"] = {"effort": reasoning}
    if private:
        out["provider"] = {"data_collection": "deny"}
    return out


def verify_multi(key: str, model: str, frames: list[Frame], claim: Claim | None = None, timeout: float = 60,
                 max_tokens: int = 4000, session: requests.Session | None = None,
                 extra: dict | None = None) -> MultiVerdict:
    """One call about every box in ``frames`` (at most MAX_BOXES). Never raises."""
    n = len(numbered(frames))
    text, u, secs, err = _post(key, model, messages_multi(frames, claim), timeout, max_tokens, session, extra)
    if text is None:
        return MultiVerdict(model, False, seconds=secs, error=err)
    mv = parse_multi(model, text, n, claim)
    mv.cost = float(u.get("cost") or 0)
    mv.tokens_in, mv.tokens_out = int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)
    mv.seconds = secs
    return mv
