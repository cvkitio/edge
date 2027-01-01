"""Friendly camera names and descriptions, set in cvkit-console and used by everything that shows a camera.

NATS KV ``cvkit_cameras``: key ``<site>.<camera>`` ->
``{"name": "Car park entrance", "description": "...", "name_source": "user"|"model", ...}``.
Camera ids stay the NATS subject tokens; the name is only for people. Unnamed cameras show their id.

``name_source`` says who chose the name: "user" (typed in the console) or "model" (the vision model's suggestion,
describe.py). A name a person typed always wins: a model suggestion replaces it only when the owner presses apply.
Older records are just ``{"name": ...}`` and count as "user". Unknown fields are kept on every write.
"""

from __future__ import annotations

import json
import re

BUCKET = "cvkit_cameras"


def key(site: str, camera: str) -> str:
    return f"{site}.{camera}"


async def bucket(js):
    try:
        return await js.key_value(BUCKET)
    except Exception:  # noqa: BLE001
        return await js.create_key_value(bucket=BUCKET, history=5, description="camera friendly names (cvkit-console)")


def clean(raw) -> dict:
    """A KV record as a dict with ``name``, ``description`` and ``name_source`` filled in (other fields kept)."""
    d = dict(raw) if isinstance(raw, dict) else {}
    d["name"] = " ".join(str(d.get("name") or "").split())
    d["description"] = " ".join(str(d.get("description") or "").split())
    if d.get("name_source") not in ("user", "model"):
        d["name_source"] = "user" if d["name"] else ""
    return d


async def load_all(kv) -> dict[str, dict]:
    """{"<site>.<camera>": record} for every camera with a name or a description."""
    try:
        keys = await kv.keys()
    except Exception:  # noqa: BLE001  empty bucket
        return {}
    out = {}
    for k in keys:
        try:
            d = clean(json.loads((await kv.get(k)).value))
        except Exception:  # noqa: BLE001
            continue
        if d["name"] or d["description"]:
            out[k] = d
    return out


def names_of(info: dict[str, dict]) -> dict[str, str]:
    return {k: d["name"] for k, d in info.items() if d.get("name")}


async def load(kv) -> dict[str, str]:
    """{"<site>.<camera>": name} for every named camera."""
    return names_of(await load_all(kv))


def label(names: dict[str, str], site: str, camera: str) -> str:
    return names.get(key(site, camera)) or camera


def unique(name: str, taken: set[str]) -> str:
    """``name``, or "name 2", "name 3"... when another camera of the site already has it (case-insensitive)."""
    low = {t.lower() for t in taken}
    if name.lower() not in low:
        return name
    base = re.sub(r"\s+\d+$", "", name)
    n = 2
    while f"{base} {n}".lower() in low:
        n += 1
    return f"{base} {n}"


def merge(old: dict | None, name: str, description: str, force: bool, **extra) -> tuple[dict, bool]:
    """A model suggestion folded into a camera's record: (new record, whether the name changed).

    ``force`` (the owner pressed apply): the suggestion's name and description replace what's there.
    Otherwise (automatic or bulk describe) a name a person typed stays, and so does a description already there;
    only a camera with no name, or a name the model chose, takes the suggested name.
    """
    d = clean(old)
    user_named = d["name"] and d["name_source"] == "user"
    took_name = False
    if name and (force or not user_named):
        took_name = d["name"] != name
        d["name"], d["name_source"] = name, "model"
    if description and (force or not d["description"] or not user_named):
        d["description"] = description
    d.update({k: v for k, v in extra.items() if v is not None})
    return d, took_name


# Cameras an owner removed from the console (KV ``cvkit_cameras_removed``, same ``<site>.<camera>`` keys):
# {"site", "camera", "by", "at"}. Removed cameras leave the camera lists, pickers and the default events list;
# nothing is deleted (events and clips age out of their streams as usual) and Restore brings them back.
REMOVED_BUCKET = "cvkit_cameras_removed"


async def removed_bucket(js):
    try:
        return await js.key_value(REMOVED_BUCKET)
    except Exception:  # noqa: BLE001
        return await js.create_key_value(bucket=REMOVED_BUCKET, history=5,
                                         description="cameras removed from cvkit-console (restorable)")


async def load_removed(kv) -> dict[str, dict]:
    """{"<site>.<camera>": record} for every removed camera."""
    try:
        keys = await kv.keys()
    except Exception:  # noqa: BLE001  empty bucket
        return {}
    out = {}
    for k in keys:
        try:
            d = json.loads((await kv.get(k)).value)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(d, dict) and d.get("site") and d.get("camera"):
            out[k] = d
    return out
