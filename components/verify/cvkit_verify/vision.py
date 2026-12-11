"""Ask a vision model whether a Tier 1 detection is real (OpenRouter, OpenAI-compatible API).

Shared by the verify service and the benchmark, so the benchmark measures exactly
what production sends: the snapshot (the detector's box is drawn on it) plus a
zoomed crop around the box, which is what lets a model judge a person 30 m away
in a 960 px fisheye frame.
"""

from __future__ import annotations

import base64
import io
import json
import re
import time
from dataclasses import asdict, dataclass, field

import requests
from PIL import Image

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


def extras(claim: Claim) -> tuple[str, list[dict]]:
    """The prompt text and reference images for the rules' watch phrases and the known subjects, if any.

    Kept short on purpose: it rides on every check of a camera the rules cover, so each phrase is one line and the
    model answers with ids ("w1"), not the phrases."""
    text, images = [], []
    ws = phrases(claim)
    if ws:
        text.append('Watch list: which of these does the picture show, in or right around the box? Put their ids in '
                    '"matches" (only what you can actually see; [] if none), not in the description.')
        text += [f"- {_wid(i)}: {w}" for i, w in enumerate(ws)]
    if claim.subjects:
        text.append("These are known subjects at this site. The pictures after image 2 show them, in this order. "
                    "If the main object in the box is one of them, put that exact name in \"subject\"; if it is not, "
                    "or you can't tell, put null. Only name one when it clearly looks the same.")
        n = 3
        for s in claim.subjects:
            refs = s.get("refs") or []
            where = f"image{'s' if len(refs) > 1 else ''} {', '.join(str(n + k) for k in range(len(refs)))}"
            text.append(f'- "{s["name"]}"' + (f" ({s['description']})" if s.get("description") else "") + f": {where}")
            images += [{"type": "image_url", "image_url": {"url": _data_url(r)}} for r in refs]
            n += len(refs)
    if text:
        text.append('Add to the JSON: "detail": "<the specific kind you see, e.g. forest raven, possum, white van>"'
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


def parse(model: str, text: str, claim: Claim | None = None) -> Verdict:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return Verdict(model, False, error="no JSON in answer", raw=text or "")
    try:
        d = json.loads(m.group(0))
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
                    detail=str(d.get("detail") or "")[:80], raw=text)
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
    except (ValueError, TypeError) as ex:
        return Verdict(model, False, error=f"bad JSON: {ex}", raw=text)


def verify(key: str, model: str, jpeg: bytes, claim: Claim, timeout: float = 60, max_tokens: int = 4000,
           session: requests.Session | None = None) -> Verdict:
    """One verification call. Never raises: failures come back as ok=False with ``error`` set."""
    body = {"model": model, "messages": messages(jpeg, claim), "max_tokens": max_tokens, "temperature": 0,
            "usage": {"include": True}}
    t0 = time.monotonic()
    try:
        r = (session or requests).post(API, json=body, timeout=timeout, headers={
            "Authorization": f"Bearer {key}", "X-Title": "cvkit-verify",
            "HTTP-Referer": "https://github.com/cvkitio/edge"})
        secs = time.monotonic() - t0
        if r.status_code != 200:
            return Verdict(model, False, seconds=secs, error=f"HTTP {r.status_code}: {r.text[:200]}")
        j = r.json()
        if "error" in j:
            return Verdict(model, False, seconds=secs, error=str(j["error"])[:200])
        msg = j["choices"][0]["message"]
        v = parse(model, msg.get("content") or "", claim)
        u = j.get("usage") or {}
        v.cost = float(u.get("cost") or 0)
        v.tokens_in, v.tokens_out = int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)
        v.seconds = secs
        return v
    except (requests.RequestException, ValueError, KeyError, IndexError) as ex:
        return Verdict(model, False, seconds=time.monotonic() - t0, error=f"{type(ex).__name__}: {ex}"[:200])
