"""Name and describe a camera from one still of its view (OpenRouter vision model, the same API as vision.py).

The console asks for this when the owner presses "Suggest name", for every camera with no name yet, or (behind
``auto_describe``) when a camera first heartbeats. One call, one small picture, a short JSON answer:

    {"name": "Car park entrance", "description": "Outdoor view of ...", "setting": "outdoor", "light": "day"}

The model is told never to identify people or read number plates; ``clean`` also drops any sentence that looks
like it carries a plate.
"""

from __future__ import annotations

import io
import json
import re
import time
from dataclasses import asdict, dataclass

import requests
from PIL import Image

from .vision import API, _data_url

MAX_WIDTH = 768        # enough to tell a car park from a corridor, and a few hundred image tokens
SYSTEM = """You name security cameras from one still of their view, so people can tell cameras apart.

Return ONLY JSON:
{"name": "<2-4 words>", "description": "<1-2 sentences>", "setting": "indoor|outdoor|unknown", "light": "day|night|unknown"}

- "name": at most 4 words, specific and useful: what the camera watches, e.g. "Car park entrance", "School corridor",
  "Building site gate", "Bus station platform", "Lobby front desk", "Street corner". Plain words, sentence case,
  no camera ids, no "camera" or "view of".
- "description": what the view covers: the area, entrances, doors or gates, and what normally moves there
  (people walking, cars parking, trucks delivering). Say indoor or outdoor, and day or night if it is obvious.
- Never identify or describe individual people (no names, faces, clothing details), and never write down number
  plates, signs with personal details or other identifying text.
- Ignore text burnt into the picture (timestamps, camera titles, street or company names): describe the view.
- Black-and-white, infrared or thermal footage: say so in the description, and say night only when the scene
  is clearly dark.
- Name what the camera mainly looks at; don't guess unusual places (an airfield, a market) without clear signs."""

PLATE = re.compile(r"\b(?=[A-Z0-9-]{5,8}\b)(?=[A-Z0-9-]*\d)(?=[A-Z0-9-]*[A-Z])[A-Z0-9]+(?:-[A-Z0-9]+)?\b")


@dataclass
class Suggestion:
    model: str
    ok: bool
    name: str = ""
    description: str = ""
    setting: str = "unknown"
    light: str = "unknown"
    cost: float = 0.0           # USD, as charged by OpenRouter
    seconds: float = 0.0
    error: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def shrink(jpeg: bytes, width: int = MAX_WIDTH) -> bytes:
    """The still at most ``width`` px wide (as sent: fewer image tokens, same answer)."""
    im = Image.open(io.BytesIO(jpeg))
    if im.width <= width:
        return jpeg
    im = im.convert("RGB").resize((width, round(im.height * width / im.width)), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def messages(jpeg: bytes) -> list[dict]:
    # The camera id is left out on purpose: ids like "07-meva-2018-..." would leak into the name.
    return [{"role": "system", "content": SYSTEM},
            {"role": "user", "content": [{"type": "text", "text": "Name and describe this camera's view."},
                                         {"type": "image_url", "image_url": {"url": _data_url(shrink(jpeg))}}]}]


def clean_name(s) -> str:
    """At most 5 words and 40 characters, no quotes or trailing full stop, first letter upper case."""
    s = re.sub(r"[\"'`*_#]|\.$", "", " ".join(str(s or "").split())).strip(" -:,.")
    s = re.sub(r"(?i)^(the view of|view of|camera|cam)\b\s*[:\-]?\s*", "", s)
    s = re.sub(r"(?i)\s+(camera|cam|view)$", "", s) or s
    s = " ".join(s.split()[:5])[:40].strip()   # asked for 2-4; a fifth word beats a phrase cut in half
    s = re.sub(r"(?i)(\s+(and|or|of|with|by|to|at|on|in|for|from|near|the|a|an|&))+$", "", s)   # cut off mid-phrase
    return s[:1].upper() + s[1:]


def clean_description(s) -> str:
    """At most 2 sentences and 300 characters; sentences carrying something plate-like are dropped."""
    s = " ".join(str(s or "").split())
    sents = [x for x in re.split(r"(?<=[.!?])\s+", s) if x and not PLATE.search(x)]
    return " ".join(sents[:2])[:300].strip()


def parse(model: str, text: str) -> Suggestion:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return Suggestion(model, False, error="no JSON in answer")
    try:
        d = json.loads(m.group(0))
    except ValueError as ex:
        return Suggestion(model, False, error=f"bad JSON: {ex}")
    if not isinstance(d, dict):
        return Suggestion(model, False, error="answer is not an object")
    name = clean_name(d.get("name"))
    if not name:
        return Suggestion(model, False, error="no name in answer")
    pick = lambda v, ok: str(v).strip().lower() if str(v).strip().lower() in ok else "unknown"  # noqa: E731
    return Suggestion(model, True, name=name, description=clean_description(d.get("description")),
                      setting=pick(d.get("setting"), ("indoor", "outdoor")), light=pick(d.get("light"), ("day", "night")))


def suggest(key: str, model: str, jpeg: bytes, timeout: float = 60, max_tokens: int = 1500,
            session: requests.Session | None = None) -> Suggestion:
    """One call. Never raises: failures come back as ok=False with ``error`` set."""
    body = {"model": model, "messages": messages(jpeg), "max_tokens": max_tokens, "temperature": 0,
            "usage": {"include": True}}
    t0 = time.monotonic()
    try:
        r = (session or requests).post(API, json=body, timeout=timeout, headers={
            "Authorization": f"Bearer {key}", "X-Title": "cvkit-console",
            "HTTP-Referer": "https://github.com/cvkitio/edge"})
        secs = time.monotonic() - t0
        if r.status_code != 200:
            return Suggestion(model, False, seconds=secs, error=f"HTTP {r.status_code}: {r.text[:200]}")
        j = r.json()
        if "error" in j:
            return Suggestion(model, False, seconds=secs, error=str(j["error"])[:200])
        s = parse(model, j["choices"][0]["message"].get("content") or "")
        s.cost, s.seconds = float((j.get("usage") or {}).get("cost") or 0), secs
        return s
    except (requests.RequestException, ValueError, KeyError, IndexError, OSError) as ex:
        return Suggestion(model, False, seconds=time.monotonic() - t0, error=f"{type(ex).__name__}: {ex}"[:200])
