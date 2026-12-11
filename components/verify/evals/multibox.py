"""Multi-box vs one-box: the same Tier 1 boxes asked one per call and all in one call, scored per box.

Frames come from the public dataset pools (MEVA, Open Images, ENA24) with the live Hailo model's detections on them
(``dets-*.json`` from ``pi_detect.py``, see datasets/README.md). Every detection is judged against the dataset's truth
with the same rules as the benchmark cases (``build.judge``); frames with at least ``--min-boxes`` judged detections
are used, up to 8 boxes each (the highest-scoring, as the service would send).

  OPENROUTER_API_KEY=... python -m evals.multibox --models xiaomi/mimo-v2.6-flash,anthropic/claude-haiku-5.5 \
      --frames 12 --out /tmp/multibox.json
  OPENROUTER_API_KEY=... python -m evals.multibox --multi-only --private --models z-ai/glm-5.3-flash,xiaomi/mimo-v2.6-flash#off

A model ending in "#off" (or "#low") is asked with reasoning off (low effort).
"""

from __future__ import annotations

import argparse
import json
import os
import random
import statistics
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image

from cvkit_verify import vision
from evals.datasets.build import judge
from evals.datasets.common import COCO_FAMILY, snapshot, unletterbox

D = Path("/srv/data/cvkit/verify/datasets")
SETS = (("seq-m", "dets-m.json"), ("seq-a", "dets-a.json"))


def frames(n: int, min_boxes: int, seed: int) -> list[dict]:
    """Up to n frames, each {"id", "img", "boxes": [{"label", "confidence", "bbox", "truth", "labels"}]}."""
    out = []
    for seqname, detname in SETS:
        if not (D / seqname / "index.json").exists():
            continue
        index = json.loads((D / seqname / "index.json").read_text())
        dets = json.loads((D / detname).read_text())["frames"]
        pools: dict[str, dict] = {}
        for meta, fd in zip(index, dets):
            pool = pools.setdefault(meta["pool"], {r["id"]: r for r in json.loads(
                (Path(meta["pool"]) / "pool.json").read_text())["records"]})
            rec = pool[meta["id"]]
            w, h = meta["size"]
            boxes = []
            for d in sorted(fd, key=lambda d: -d["confidence"]):
                fam = COCO_FAMILY.get(d["label"])
                if not fam:
                    continue
                box = unletterbox(d["box"], w, h)
                if (box[2] - box[0]) * (box[3] - box[1]) < 0.0004:
                    continue
                kind, labels, _ = judge(rec, fam, box)
                if kind != "drop":
                    boxes.append({"label": d["label"], "confidence": round(d["confidence"], 3), "bbox": box,
                                  "truth": kind == "real", "labels": labels})
            if len(boxes) >= min_boxes:
                out.append({"id": rec["id"], "source": rec["source"], "path": str(Path(meta["pool"]) / rec["file"]),
                            "boxes": boxes[: vision.MAX_BOXES]})
    rnd = random.Random(seed)
    # prefer frames that mix real and false boxes, then any; spread over the sources
    mixed = [f for f in out if len({b["truth"] for b in f["boxes"]}) == 2]
    rest = [f for f in out if f not in mixed]
    rnd.shuffle(mixed)
    rnd.shuffle(rest)
    return (mixed + rest)[:n]


def score(b: dict, v: vision.Verdict | None) -> dict:
    ok = bool(v and v.ok)
    return {"answered": ok, "verdict": ok and v.real == b["truth"],
            "label": ok and b["truth"] and v.label in b["labels"]}


def run_model(key: str, model: str, fr: list[dict], workers: int = 6, single_too: bool = True,
              private: bool = False) -> dict:
    """``model`` may end in "#off" or "#low" (reasoning off / low effort, multi-box calls only)."""
    model, _, reasoning = model.partition("#")
    extra = vision.body_extra(reasoning, private)
    single, multi = [], []

    def one_box(args):
        f, b = args
        img = Image.open(f["path"])
        jpg = snapshot(img, b["bbox"], b["label"], b["confidence"])
        v = vision.verify(key, model, jpg, vision.Claim(b["label"], b["confidence"], b["bbox"], f["source"]),
                          timeout=90, max_tokens=3000)
        return {"frame": f["id"], **score(b, v), "cost": v.cost, "tokens_in": v.tokens_in, "tokens_out": v.tokens_out,
                "seconds": v.seconds, "error": v.error, "real": v.real if v.ok else None}

    def all_boxes(f):
        img = Image.open(f["path"])
        top = f["boxes"][0]
        base = snapshot(img, top["bbox"], top["label"], top["confidence"])
        boxes = [vision.Box(str(i), b["label"], b["confidence"], b["bbox"],
                            jpeg=snapshot(img, b["bbox"], b["label"], b["confidence"])) for i, b in enumerate(f["boxes"])]
        mv = vision.verify_multi(key, model, [vision.Frame(f["source"], base, boxes)], timeout=120, max_tokens=4000,
                                 extra=extra)
        rows = [{"frame": f["id"], **score(b, mv.boxes.get(i + 1)), "real": (mv.boxes[i + 1].real if i + 1 in mv.boxes
                                                                             else None)}
                for i, b in enumerate(f["boxes"])]
        return {"frame": f["id"], "boxes": len(f["boxes"]), "ok": mv.ok, "answered": len(mv.boxes), "cost": mv.cost,
                "tokens_in": mv.tokens_in, "tokens_out": mv.tokens_out, "seconds": mv.seconds, "error": mv.error,
                "rows": rows, "description": mv.description}

    with ThreadPoolExecutor(workers) as ex:
        if single_too:
            single = list(ex.map(one_box, [(f, b) for f in fr for b in f["boxes"]]))
        multi = list(ex.map(all_boxes, fr))
    return {"model": model + (f"#{reasoning}" if reasoning else ""), "single": single, "multi": multi}


def _pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, round(q * (len(xs) - 1)))] if xs else 0.0


def summary(r: dict) -> dict:
    s, m = r["single"], r["multi"]
    mrows = [x for c in m for x in c["rows"]]

    def acc(rows, k):
        return round(sum(x[k] for x in rows) / len(rows), 3) if rows else None

    out = {"model": r["model"], "boxes": len(mrows), "frames": len(m)}
    if s:
        out["one_box"] = {"answered": acc(s, "answered"), "verdict": acc(s, "verdict"), "calls": len(s),
                          "cost": round(sum(x["cost"] for x in s), 5),
                          "tokens_in_per_call": round(statistics.mean(x["tokens_in"] for x in s)),
                          "tokens_out_per_call": round(statistics.mean(x["tokens_out"] for x in s)),
                          "p50_s": round(statistics.median(x["seconds"] for x in s), 1),
                          "p95_s": round(_pct([x["seconds"] for x in s], 0.95), 1)}
    secs = [x["seconds"] for x in m]
    out["multi_box"] = {"answered": acc(mrows, "answered"), "verdict": acc(mrows, "verdict"), "calls": len(m),
                        "cost": round(sum(x["cost"] for x in m), 5),
                        "cost_per_call": round(sum(x["cost"] for x in m) / len(m), 6) if m else None,
                        "tokens_in_per_call": round(statistics.mean(x["tokens_in"] for x in m)) if m else 0,
                        "tokens_out_per_call": round(statistics.mean(x["tokens_out"] for x in m)) if m else 0,
                        "p50_s": round(statistics.median(secs), 1) if secs else None,
                        "p95_s": round(_pct(secs, 0.95), 1), "max_s": round(max(secs), 1) if secs else None,
                        "failed_calls": sum(1 for x in m if not x["ok"]),
                        "errors": [x["error"] for x in m if x["error"]]}
    return out


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--models", default="xiaomi/mimo-v2.6-flash")
    ap.add_argument("--frames", type=int, default=10)
    ap.add_argument("--min-boxes", type=int, default=3)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", default="")
    ap.add_argument("--list", action="store_true", help="only list the frames")
    ap.add_argument("--multi-only", action="store_true", help="skip the one-box calls")
    ap.add_argument("--private", action="store_true",
                    help="only providers that neither keep nor train on prompts (OpenRouter data_collection=deny)")
    a = ap.parse_args(argv)
    fr = frames(a.frames, a.min_boxes, a.seed)
    print(f"{len(fr)} frames, {sum(len(f['boxes']) for f in fr)} boxes "
          f"({sum(b['truth'] for f in fr for b in f['boxes'])} real)")
    for f in fr:
        print(f"  {f['id']}: {len(f['boxes'])} boxes, {sum(b['truth'] for b in f['boxes'])} real")
    if a.list:
        return
    key = os.environ["OPENROUTER_API_KEY"]
    results = [run_model(key, m, fr, single_too=not a.multi_only, private=a.private) for m in a.models.split(",")]
    sums = [summary(r) for r in results]
    print(json.dumps(sums, indent=1))
    if a.out:
        Path(a.out).write_text(json.dumps({"frames": [{k: v for k, v in f.items()} for f in fr], "results": results,
                                           "summary": sums}, indent=1, default=str))


if __name__ == "__main__":
    main()
