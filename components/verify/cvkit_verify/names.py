"""Friendly camera names, set in cvkit-console and used by everything that shows a camera.

NATS KV ``cvkit_cameras``: key ``<site>.<camera>`` -> {"name": "Parking area"}. Camera ids stay the NATS subject tokens;
the name is only for people. Unnamed cameras show their id.
"""

from __future__ import annotations

import json

BUCKET = "cvkit_cameras"


def key(site: str, camera: str) -> str:
    return f"{site}.{camera}"


async def bucket(js):
    try:
        return await js.key_value(BUCKET)
    except Exception:  # noqa: BLE001
        return await js.create_key_value(bucket=BUCKET, history=5, description="camera friendly names (cvkit-console)")


async def load(kv) -> dict[str, str]:
    """{"<site>.<camera>": name} for every named camera."""
    try:
        keys = await kv.keys()
    except Exception:  # noqa: BLE001  empty bucket
        return {}
    out = {}
    for k in keys:
        try:
            n = str(json.loads((await kv.get(k)).value).get("name", "")).strip()
        except Exception:  # noqa: BLE001
            continue
        if n:
            out[k] = n
    return out


def label(names: dict[str, str], site: str, camera: str) -> str:
    return names.get(key(site, camera)) or camera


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
