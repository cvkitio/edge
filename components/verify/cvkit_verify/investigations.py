"""Investigations: a case file of events whose clips are kept until someone deletes them.

Clips live on the edge boxes and are deleted there by age and disk limits; snapshots and events age out of the
hub's streams. Attaching an event to an investigation therefore COPIES everything needed to show it later into
storage of its own, at that moment:

  - the clip (MP4) and its metadata, fetched from the edge box (if the box no longer has it, the event and its
    snapshot are kept anyway and the item says the clip was missing),
  - the snapshot (JPEG) from the hub's DETECT stream,
  - the event itself (Tier 1 claim, the model's verdict and description) and its review mark.

Nothing expires on its own. Removing an item or deleting an investigation is an explicit owner action; closing an
investigation keeps everything.

Storage sits behind ``InvestigationStore``. ``NatsInvestigationStore`` keeps it on the hub's JetStream:

  KV ``cvkit_investigations``           ``inv.<id>`` -> the investigation (title, notes, status, who, when, sites)
                                        ``item.<id>.<event id>`` -> one attached event (one key each, so items can
                                        be added at the same time without overwriting one another)
  object store ``cvkit_investigation_clips``   ``<id>/<event id>/clip.mp4`` and ``.../snapshot.jpg``

Both are file storage with no max age and no TTL. The object store's stream uses discard-new, so if a byte limit
is ever set (``[console] investigation_max_bytes``) a full bucket refuses new clips rather than dropping old ones.
Clips are written and read in 128 KB chunks (the object store's own chunking), and read back one chunk at a time,
so serving or exporting a clip never holds the whole thing in memory.

``MemoryInvestigationStore`` is the same thing in memory, for tests. A cloud backend (S3, for the cvkit+ cloud)
implements the same few methods: JSON documents by key, and blobs by name with ranged reads.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import html
import json
import logging
import re
import secrets
import zipfile
from typing import AsyncIterator

log = logging.getLogger("cvkit_console.investigations")

KV_BUCKET = "cvkit_investigations"
OBJ_BUCKET = "cvkit_investigation_clips"
ID = re.compile(r"[a-z0-9]{6,32}")
EVENT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
STATUSES = ("open", "closed")
READ_CHUNK = 128 * 1024


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def new_id() -> str:
    return secrets.token_hex(5)


def clean_text(s, limit: int) -> str:
    return str(s or "").strip()[:limit]


def clip_name(iid: str, eid: str) -> str:
    return f"{iid}/{eid}/clip.mp4"


def snapshot_name(iid: str, eid: str) -> str:
    return f"{iid}/{eid}/snapshot.jpg"


class StorageFull(Exception):
    """The store refused a write because it is full (a limit was set and reached)."""


class InvestigationStore:
    """Where investigations are kept. JSON documents by key, and blobs (clips, snapshots) by name.

    Keys: ``inv.<id>`` and ``item.<id>.<event id>``. Blob names: ``<id>/<event id>/clip.mp4`` and ``snapshot.jpg``.
    An S3 backend maps documents to small JSON objects and blobs to objects, with ``Range`` reads.
    """

    async def docs(self) -> dict[str, dict]:
        """Every document, by key (read once at start; the console keeps them in memory after that)."""
        raise NotImplementedError

    async def put_doc(self, key: str, doc: dict) -> None:
        raise NotImplementedError

    async def delete_doc(self, key: str) -> None:
        raise NotImplementedError

    async def put_blob(self, name: str, data: bytes, content_type: str) -> dict:
        """Store a blob and return {"size", "sha256"} (hex). Raises StorageFull when the store refuses it."""
        raise NotImplementedError

    async def read_blob(self, name: str, start: int = 0, end: int | None = None) -> AsyncIterator[bytes]:
        """Bytes [start, end) of a blob, a chunk at a time."""
        raise NotImplementedError
        yield b""  # pragma: no cover

    async def blob_size(self, name: str) -> int | None:
        raise NotImplementedError

    async def delete_blob(self, name: str) -> None:
        raise NotImplementedError

    async def usage(self) -> dict:
        """{"bytes": stored, "objects": blob count, "limit": byte limit or 0}."""
        raise NotImplementedError


class MemoryInvestigationStore(InvestigationStore):
    """In memory: for tests, and the reference for what a backend must do."""

    def __init__(self, limit: int = 0):
        self.docs_: dict[str, dict] = {}
        self.blobs: dict[str, bytes] = {}
        self.limit = limit

    async def docs(self) -> dict[str, dict]:
        return json.loads(json.dumps(self.docs_))

    async def put_doc(self, key: str, doc: dict) -> None:
        self.docs_[key] = json.loads(json.dumps(doc))

    async def delete_doc(self, key: str) -> None:
        self.docs_.pop(key, None)

    async def put_blob(self, name: str, data: bytes, content_type: str) -> dict:
        if self.limit and sum(map(len, self.blobs.values())) + len(data) > self.limit:
            raise StorageFull(name)
        self.blobs[name] = bytes(data)
        return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    async def read_blob(self, name: str, start: int = 0, end: int | None = None) -> AsyncIterator[bytes]:
        data = self.blobs[name]
        end = len(data) if end is None else min(end, len(data))
        for i in range(start, end, READ_CHUNK):
            await asyncio.sleep(0)
            yield data[i:min(end, i + READ_CHUNK)]

    async def blob_size(self, name: str) -> int | None:
        return len(self.blobs[name]) if name in self.blobs else None

    async def delete_blob(self, name: str) -> None:
        self.blobs.pop(name, None)

    async def usage(self) -> dict:
        return {"bytes": sum(map(len, self.blobs.values())), "objects": len(self.blobs), "limit": self.limit}


class NatsInvestigationStore(InvestigationStore):
    """KV ``cvkit_investigations`` for the documents, object store ``cvkit_investigation_clips`` for the blobs."""

    def __init__(self, js, kv, obs, bucket: str):
        self.js, self.kv, self.obs, self.bucket = js, kv, obs, bucket

    @classmethod
    async def open(cls, js, kv_bucket: str = KV_BUCKET, obj_bucket: str = OBJ_BUCKET,
                   max_bytes: int = 0) -> "NatsInvestigationStore":
        from nats.js.api import ObjectStoreConfig, StorageType
        try:
            kv = await js.key_value(kv_bucket)
        except Exception:  # noqa: BLE001  first start
            kv = await js.create_key_value(bucket=kv_bucket, history=5, storage=StorageType.FILE,
                                           description="cvkit investigations (kept until deleted)")
        try:
            obs = await js.object_store(obj_bucket)
        except Exception:  # noqa: BLE001  first start: no TTL, no max age; discard-new, so never drops old clips
            obs = await js.create_object_store(obj_bucket, config=ObjectStoreConfig(
                description="cvkit investigation clips and snapshots (kept until deleted)",
                storage=StorageType.FILE, max_bytes=max_bytes or -1))
        return cls(js, kv, obs, obj_bucket)

    async def docs(self) -> dict[str, dict]:
        try:
            keys = await self.kv.keys()
        except Exception:  # noqa: BLE001  empty bucket
            return {}
        out = {}
        for k in keys:
            try:
                out[k] = json.loads((await self.kv.get(k)).value)
            except Exception as ex:  # noqa: BLE001  deleted meanwhile, or not JSON
                log.warning("investigations: can't read %s: %s", k, type(ex).__name__)
        return out

    async def put_doc(self, key: str, doc: dict) -> None:
        await self.kv.put(key, json.dumps(doc).encode())

    async def delete_doc(self, key: str) -> None:
        try:
            await self.kv.purge(key)
        except Exception:  # noqa: BLE001  not there
            pass

    async def put_blob(self, name: str, data: bytes, content_type: str) -> dict:
        from nats.js.api import ObjectMeta
        from nats.js.errors import APIError
        try:
            info = await self.obs.put(name, data, meta=ObjectMeta(name=name, headers={"Content-Type": content_type}))
        except APIError as ex:   # discard-new refuses the chunk when a limit is reached
            if "maximum" in str(ex).lower() or "insufficient" in str(ex).lower() or ex.err_code in (10047, 10077):
                raise StorageFull(name) from None
            raise
        return {"size": info.size, "sha256": hashlib.sha256(data).hexdigest()}

    async def read_blob(self, name: str, start: int = 0, end: int | None = None) -> AsyncIterator[bytes]:
        info = await self.obs.get_info(name)
        end = info.size if end is None else min(end, info.size)
        if not info.size or start >= end:
            return
        subj = f"$O.{self.bucket}.C.{info.nuid}"
        sub = await self.js.subscribe(subj, stream=f"OBJ_{self.bucket}", ordered_consumer=True)
        pos = 0
        try:
            while pos < end:
                m = await sub.next_msg(timeout=15)
                a, b = pos, pos + len(m.data)
                pos = b
                if b > start:
                    yield m.data[max(0, start - a):min(len(m.data), end - a)]
                if m.metadata.num_pending == 0:
                    break
        finally:
            try:
                await sub.unsubscribe()
            except Exception:  # noqa: BLE001
                pass

    async def blob_size(self, name: str) -> int | None:
        try:
            return (await self.obs.get_info(name)).size
        except Exception:  # noqa: BLE001
            return None

    async def delete_blob(self, name: str) -> None:
        try:
            await self.obs.delete(name)
        except Exception:  # noqa: BLE001  not there
            pass

    async def usage(self) -> dict:
        si = await self.js.stream_info(f"OBJ_{self.bucket}")
        objects = 0
        try:
            objects = sum(1 for o in await self.obs.list(ignore_deletes=True) if not o.deleted)
        except Exception:  # noqa: BLE001  empty
            pass
        limit = si.config.max_bytes if si.config.max_bytes and si.config.max_bytes > 0 else 0
        return {"bytes": si.state.bytes, "objects": objects, "limit": limit}


class Investigations:
    """Investigations and their items in memory, written through to the store."""

    def __init__(self, store: InvestigationStore):
        self.store = store
        self.invs: dict[str, dict] = {}
        self.items: dict[str, dict[str, dict]] = {}   # investigation id -> event id -> item
        self.lock = asyncio.Lock()
        self.copying = asyncio.Semaphore(2)            # clips held in memory at once while attaching

    async def load(self) -> None:
        docs = await self.store.docs()
        for k, d in docs.items():
            if k.startswith("inv."):
                self.invs[d["id"]] = d
        for k, d in docs.items():
            if k.startswith("item."):
                iid = k.split(".")[1]
                if iid in self.invs:
                    self.items.setdefault(iid, {})[d["event_id"]] = d
        log.info("investigations: %d loaded", len(self.invs))

    # -- investigations ----------------------------------------------------------------------------------------------
    def summary(self, inv: dict) -> dict:
        items = list(self.items.get(inv["id"], {}).values())
        times = sorted(i.get("ts") or "" for i in items if i.get("ts"))
        cover = next((i["event_id"] for i in sorted(items, key=lambda i: i.get("ts") or "") if i.get("snapshot")), None)
        return {**inv, "item_count": len(items), "first": times[0] if times else None,
                "last": times[-1] if times else None, "cover": cover,
                "bytes": sum((i.get("clip") or {}).get("size", 0) + (i.get("snapshot") or {}).get("size", 0) for i in items),
                "clips_missing": sum(1 for i in items if i.get("clip_missing"))}

    def full(self, inv: dict) -> dict:
        items = sorted(self.items.get(inv["id"], {}).values(), key=lambda i: i.get("ts") or "")
        return {**self.summary(inv), "items": items}

    async def create(self, title: str, notes: str, by: str, sites: list[str]) -> dict:
        inv = {"id": new_id(), "title": clean_text(title, 120) or "Untitled investigation", "notes": clean_text(notes, 4000),
               "status": "open", "created_by": by, "created_at": now_iso(), "updated_at": now_iso(),
               "closed_at": None, "sites": sorted(set(sites))}
        await self.store.put_doc(f"inv.{inv['id']}", inv)
        self.invs[inv["id"]] = inv
        self.items[inv["id"]] = {}
        return inv

    async def update(self, iid: str, changes: dict, by: str) -> dict:
        async with self.lock:
            inv = dict(self.invs[iid])
            if "title" in changes:
                inv["title"] = clean_text(changes["title"], 120) or inv["title"]
            if "notes" in changes:
                inv["notes"] = clean_text(changes["notes"], 4000)
            if "status" in changes:
                st = changes["status"]
                if st not in STATUSES:
                    raise ValueError("status must be open or closed")
                if st != inv["status"]:
                    inv["status"] = st
                    inv["closed_at"] = now_iso() if st == "closed" else None
                    inv["closed_by"] = by if st == "closed" else None
            inv["updated_at"] = now_iso()
            await self.store.put_doc(f"inv.{iid}", inv)
            self.invs[iid] = inv
            return inv

    async def delete(self, iid: str) -> int:
        """Delete an investigation and everything copied into it. Returns how many items went."""
        async with self.lock:
            items = self.items.pop(iid, {})
            for eid, it in items.items():
                await self._drop_item(iid, eid, it)
            await self.store.delete_doc(f"inv.{iid}")
            self.invs.pop(iid, None)
            return len(items)

    # -- items --------------------------------------------------------------------------------------------------------
    async def _drop_item(self, iid: str, eid: str, it: dict) -> None:
        for part in ("clip", "snapshot"):
            if it.get(part):
                await self.store.delete_blob(it[part]["object"])
        await self.store.delete_doc(f"item.{iid}.{eid}")

    async def remove_item(self, iid: str, eid: str) -> None:
        async with self.lock:
            it = self.items.get(iid, {}).pop(eid)
            await self._drop_item(iid, eid, it)
            await self._touch(iid)

    async def update_item(self, iid: str, eid: str, note: str) -> dict:
        async with self.lock:
            it = {**self.items[iid][eid], "note": clean_text(note, 2000)}
            await self.store.put_doc(f"item.{iid}.{eid}", it)
            self.items[iid][eid] = it
            return it

    async def _touch(self, iid: str, site: str = "") -> None:
        inv = dict(self.invs[iid])
        inv["updated_at"] = now_iso()
        if site and site not in inv.get("sites", []):
            inv["sites"] = sorted({*inv.get("sites", []), site})
        await self.store.put_doc(f"inv.{iid}", inv)
        self.invs[iid] = inv

    async def attach(self, iid: str, event: dict, review: dict | None, *, by: str, note: str, camera_name: str,
                     snapshot, clip) -> dict:
        """Copy an event, its snapshot and its clip into the investigation.

        ``snapshot()`` returns the JPEG or None. ``clip()`` returns (mp4 bytes, clip metadata) or raises
        LookupError with the reason it can't (gone from the edge box, box offline): the item is kept without it.
        """
        eid = event["event_id"]
        async with self.copying:
            jpeg = await snapshot()
            try:
                mp4, meta, missing = *(await clip()), ""
            except LookupError as ex:
                mp4, meta, missing = None, {}, str(ex) or "the clip couldn't be fetched"
            snap = clipd = None
            try:
                if jpeg:
                    snap = {"object": snapshot_name(iid, eid), "content_type": "image/jpeg",
                            **await self.store.put_blob(snapshot_name(iid, eid), jpeg, "image/jpeg")}
                if mp4:
                    clipd = {"object": clip_name(iid, eid), "content_type": "video/mp4",
                             **await self.store.put_blob(clip_name(iid, eid), mp4, "video/mp4"),
                             **{k: meta.get(k) for k in ("start", "end", "source", "file") if meta.get(k) is not None}}
            except StorageFull:
                for b in (snap, clipd):
                    if b:
                        await self.store.delete_blob(b["object"])
                raise
            del mp4
        v = event.get("verdict") or {}
        claim = event.get("claim") or {}
        item = {"event_id": eid, "site": event.get("site", ""), "camera": event.get("camera", ""),
                "camera_name": camera_name, "ts": event.get("ts", ""),
                "label": v.get("label") or claim.get("label", ""), "description": v.get("description") or event.get("reason", ""),
                "added_by": by, "added_at": now_iso(), "note": clean_text(note, 2000),
                "clip": clipd, "clip_missing": clipd is None, "clip_note": missing if clipd is None else "",
                "snapshot": snap, "event": event, "review": review}
        if clipd is None and not missing:
            item["clip_note"] = "the clip couldn't be fetched"
        async with self.lock:
            if iid not in self.invs:   # deleted while the clip was copying
                for b in (snap, clipd):
                    if b:
                        await self.store.delete_blob(b["object"])
                raise KeyError(iid)
            await self.store.put_doc(f"item.{iid}.{eid}", item)
            self.items.setdefault(iid, {})[eid] = item
            await self._touch(iid, item["site"])
        return item

    # -- export -------------------------------------------------------------------------------------------------------
    async def export(self, iid: str, out, *, by: str, tz: str = "UTC") -> None:
        """Write a zip of the investigation to ``out`` (``await out(bytes)``), streaming one chunk at a time.

        clips/ and snapshots/ hold the copies; manifest.json and manifest.html list every item with its SHA-256
        (checked again while writing the zip), and SHA256SUMS works with ``sha256sum -c``.
        """
        inv = self.full(self.invs[iid])
        buf = _Sink()
        zf = zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1)
        sums, rows = [], []

        async def add_blob(path: str, ref: dict) -> bool:
            zi = zipfile.ZipInfo(path, date_time=dt.datetime.now().timetuple()[:6])
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.file_size = ref.get("size", 0)
            h = hashlib.sha256()
            with zf.open(zi, "w") as f:
                async for chunk in self.store.read_blob(ref["object"]):
                    h.update(chunk)
                    f.write(chunk)
                    if buf.n > 256 * 1024:
                        await out(buf.take())
            await out(buf.take())
            sums.append(f"{h.hexdigest()}  {path}")
            return h.hexdigest() == ref.get("sha256")

        for it in inv["items"]:
            stem = f"{_stamp(it.get('ts'))}_{_safe(it.get('camera'))}_{it['event_id']}"
            row = {k: it.get(k) for k in ("event_id", "site", "camera", "camera_name", "ts", "label", "description",
                                          "added_by", "added_at", "note", "clip_missing", "clip_note")}
            for part, folder, ext in (("clip", "clips", "mp4"), ("snapshot", "snapshots", "jpg")):
                ref = it.get(part)
                if not ref:
                    continue
                path = f"{folder}/{stem}.{ext}"
                ok = await add_blob(path, ref)
                row[part] = {"file": path, "size": ref.get("size"), "sha256": ref.get("sha256"), "verified": ok,
                             **({k: ref.get(k) for k in ("start", "end", "source") if ref.get(k) is not None}
                                if part == "clip" else {})}
                if not ok:
                    log.warning("investigation %s: %s doesn't match the SHA-256 recorded when it was attached", iid, path)
            row["event"] = it.get("event")
            row["review"] = it.get("review")
            rows.append(row)
        manifest = {"schema": "cvkit.investigation.v1", "exported_at": now_iso(), "exported_by": by, "timezone": tz,
                    "investigation": {k: inv.get(k) for k in ("id", "title", "notes", "status", "created_by", "created_at",
                                                               "updated_at", "closed_at", "sites")},
                    "items": rows}
        zf.writestr("manifest.json", json.dumps(manifest, indent=2))
        zf.writestr("manifest.html", manifest_html(manifest))
        zf.writestr("SHA256SUMS", "\n".join(sums) + "\n")
        zf.close()
        await out(buf.take())


class _Sink:
    """A write-only, unseekable file for zipfile: what's written is taken out and sent as it goes."""

    def __init__(self):
        self.parts: list[bytes] = []
        self.n = 0

    def write(self, b) -> int:
        self.parts.append(bytes(b))
        self.n += len(b)
        return len(b)

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        b, self.parts, self.n = b"".join(self.parts), [], 0
        return b


def _stamp(ts) -> str:
    try:
        return dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    except ValueError:
        return "unknown-time"


def _safe(s) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", str(s or "camera"))[:40]


def _local(ts, tz: str) -> str:
    try:
        from zoneinfo import ZoneInfo
        t = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return t.astimezone(ZoneInfo(tz)).strftime("%d %b %Y %H:%M:%S %Z")
    except Exception:  # noqa: BLE001
        return str(ts or "")


def manifest_html(m: dict) -> str:
    """A page to read the export with: open it from the unzipped folder and the clips and pictures play in place."""
    e, inv, tz = html.escape, m["investigation"], m.get("timezone", "UTC")
    rows = []
    for it in m["items"]:
        clip, snap = it.get("clip"), it.get("snapshot")
        media = (f'<video controls preload="metadata" src="{e(clip["file"])}"'
                 + (f' poster="{e(snap["file"])}"' if snap else "") + "></video>") if clip else (
            f'<img src="{e(snap["file"])}" alt="">' if snap else "")
        hashes = "".join(f'<div><b>{e(p["file"])}</b><br><code>{e(p["sha256"] or "")}</code> ({p["size"]:,} bytes)'
                         f'{"" if p.get("verified") else " <b class=bad>does not match</b>"}</div>' for p in (clip, snap) if p)
        rows.append(f"""<section>
<div class="media">{media}</div>
<div><h2>{e(_local(it.get("ts"), tz))} &middot; {e(it.get("camera_name") or it.get("camera") or "")}</h2>
<p>{e(it.get("label") or "")}{(": " + e(it["description"])) if it.get("description") else ""}</p>
{f'<p class="note">{e(it["note"])}</p>' if it.get("note") else ""}
{f'<p class="bad">No clip: {e(it.get("clip_note") or "")}</p>' if it.get("clip_missing") else ""}
<dl><dt>Event</dt><dd><code>{e(it["event_id"])}</code></dd><dt>Site</dt><dd>{e(it.get("site") or "")}</dd>
<dt>Added</dt><dd>{e(_local(it.get("added_at"), tz))} by {e(it.get("added_by") or "")}</dd></dl>
{hashes}</div></section>""")
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{e(inv["title"])}</title>
<style>body{{font:15px/1.5 system-ui,sans-serif;max-width:1100px;margin:24px auto;padding:0 16px;color:#1a1d22}}
section{{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:16px;border-top:1px solid #ddd;padding:16px 0}}
video,img{{width:100%;background:#000;border-radius:6px}} h2{{font-size:16px;margin:0 0 6px}} code{{font-size:12px;word-break:break-all}}
dl{{display:grid;grid-template-columns:auto 1fr;gap:2px 10px;font-size:14px}} dt{{color:#626875}} dd{{margin:0}}
.note{{background:#f3f0eb;padding:6px 10px;border-radius:6px}} .bad{{color:#b3261e}} .meta{{color:#474c55}}
@media(max-width:700px){{section{{grid-template-columns:1fr}}}}</style></head><body>
<h1>{e(inv["title"])}</h1>
<p class="meta">Investigation <code>{e(inv["id"])}</code>, {e(inv["status"])}. Opened {e(_local(inv.get("created_at"), tz))}
by {e(inv.get("created_by") or "")}. Exported {e(_local(m["exported_at"], tz))} by {e(m.get("exported_by") or "")}.
{len(m["items"])} item(s). Times are {e(tz)}.</p>
{f'<p class="note">{e(inv["notes"])}</p>' if inv.get("notes") else ""}
<p class="meta">Each clip is the camera's own recording, copied unchanged from the edge box when it was added to the
investigation. The SHA-256 of every file is listed below and in SHA256SUMS (check with <code>sha256sum -c SHA256SUMS</code>).</p>
{"".join(rows)}
</body></html>"""
