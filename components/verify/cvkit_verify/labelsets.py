"""Detection labels per site and camera: the console's side of KV ``cvkit_labels`` (components/detect labels.py).

Keys ``<site>`` and ``<site>.<camera>`` hold {"labels": [...], "min_confidence": 0..1 (optional), "updated", "by"}.
The bucket lives on the server the site's detector uses: the edge box's own (reached through its JetStream domain,
over the leaf link) or, for a detector on the hub's NATS, the hub's. The detector applies a change live; a camera
uses its own entry, else its site's, else its detect.toml [events] labels.
"""

from __future__ import annotations

import datetime as dt
import json

BUCKET = "cvkit_labels"

# The classes the detector's models know (YOLOX and YOLOv8 exports, Hailo and ONNX): COCO-80, the usual ones first.
COMMON = ("person", "car", "truck", "bus", "motorcycle", "bicycle", "dog", "cat")
COCO80 = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat", "traffic light",
    "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat", "dog", "horse", "sheep", "cow",
    "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee",
    "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove", "skateboard", "surfboard",
    "tennis racket", "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple",
    "sandwich", "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch",
    "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse", "remote", "keyboard",
    "cell phone", "microwave", "oven", "toaster", "sink", "refrigerator", "book", "clock", "vase", "scissors",
    "teddy bear", "hair drier", "toothbrush",
)
ORDERED = COMMON + tuple(c for c in COCO80 if c not in COMMON)


def key(site: str, camera: str = "") -> str:
    return f"{site}.{camera}" if camera else site


def entry(body: dict, by: str = "") -> dict | None:
    """A validated entry from the editor, or None to delete (inherit). Raises ValueError for the person editing."""
    labels = body.get("labels")
    if labels is None or labels == []:
        return None
    if not isinstance(labels, list) or not all(isinstance(x, str) for x in labels):
        raise ValueError("labels: a list of class names")
    bad = [x for x in labels if x not in COCO80]
    if bad:
        raise ValueError(f"not classes the model knows: {', '.join(bad)}")
    out = {"labels": [x for x in ORDERED if x in set(labels)]}
    mc = body.get("min_confidence")
    if mc not in (None, ""):
        try:
            mc = float(mc)
        except (TypeError, ValueError):
            raise ValueError("min confidence: a number from 0 to 1") from None
        if not 0.0 <= mc <= 1.0:
            raise ValueError("min confidence: a number from 0 to 1")
        out["min_confidence"] = round(mc, 3)
    out["updated"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    if by:
        out["by"] = by
    return out


def effective(default: dict | None, entries: dict[str, dict], site: str, camera: str) -> dict:
    """What a camera should use, by the detector's rule: {labels, min_confidence, from}. ``default`` is the detect.toml
    list the edge reports in its heartbeat ({labels, min_confidence}), or None if it doesn't (older cvkit-detect)."""
    cam, st = entries.get(key(site, camera)), entries.get(key(site))
    conf = (default or {}).get("min_confidence")
    for e in (st, cam):
        if e and e.get("min_confidence") is not None:
            conf = e["min_confidence"]
    if cam:
        return {"labels": cam["labels"], "min_confidence": conf, "from": "camera"}
    if st:
        return {"labels": st["labels"], "min_confidence": conf, "from": "site"}
    return {"labels": (default or {}).get("labels"), "min_confidence": conf, "from": "config"}


def view(site: str, entries: dict[str, dict], revisions: dict[str, int], heartbeats: list[dict]) -> dict:
    """The editor's data for one site: its own entry, and each camera's override and effective lists (expected from
    KV, and as the edge last reported them)."""
    default, cams = None, {}
    for hb in heartbeats:
        if hb.get("labels_default") is not None and default is None:
            default = {"labels": hb["labels_default"], "min_confidence": hb.get("min_confidence_default")}
        for name, c in (hb.get("cameras") or {}).items():
            cams[name] = {"edge": hb.get("edge"), "reported": ({"labels": c["labels"], "min_confidence": c.get("min_confidence"),
                                                                 "from": c.get("labels_from")} if "labels" in c else None)}
    prefix = site + "."
    for k in entries:                                  # overrides for cameras not reporting right now
        if k.startswith(prefix):
            cams.setdefault(k[len(prefix):], {"edge": None, "reported": None})
    rows = []
    for name in sorted(cams):
        k = key(site, name)
        exp = effective(default, entries, site, name)
        rep = cams[name]["reported"]
        rows.append({"camera": name, "edge": cams[name]["edge"], "override": entries.get(k), "revision": revisions.get(k, 0),
                     "effective": exp, "reported": rep,
                     "pending": bool(rep and exp["labels"] is not None and
                                     (sorted(rep["labels"]) != sorted(exp["labels"]) or rep["min_confidence"] != exp["min_confidence"]))})
    return {"site": site, "site_entry": entries.get(key(site)), "site_revision": revisions.get(key(site), 0),
            "default": default, "cameras": rows, "classes": list(ORDERED), "common": list(COMMON),
            "edge_reports_labels": default is not None}


async def load(kv, site: str) -> tuple[dict[str, dict], dict[str, int]]:
    """The site's entries and their revisions."""
    try:
        keys = await kv.keys()
    except Exception:  # noqa: BLE001  empty bucket
        return {}, {}
    entries, revs = {}, {}
    for k in keys:
        if k != site and not k.startswith(site + "."):
            continue
        try:
            e = await kv.get(k)
            entries[k], revs[k] = json.loads(e.value), e.revision
        except Exception:  # noqa: BLE001  deleted meanwhile, or not JSON
            continue
    return entries, revs
