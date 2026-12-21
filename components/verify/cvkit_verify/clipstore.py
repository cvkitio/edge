"""Event clips for the console: files fetched from the edge box on demand, kept in a disk-backed LRU cache.

An edge box keeps its clips (cvkit-detect clips.py) and serves any clip file in chunks of up to 512 KB over NATS
request/reply (``edge.clip.<site>.<camera>``, {"file", "offset"} -> bytes, header Cvkit-Total). Over a 4G leaf
link each request costs a round trip, so:

  * a file's chunks are requested several at a time (``inflight``) and handed on in order as they arrive, so a
    browser gets the first bytes of a progressive MP4 after one round trip, not after the whole clip;
  * with HLS (clips written by newer edges carry an "hls" entry), a player fetches one ~1 s segment at a time
    and starts after the first, stepping up from the sub-stream to the main stream as the link allows;
  * every file fetched lands in a disk cache (``clip_cache_mb``, least recently used out first), and two
    requests for the same file share one fetch.

Playlists are made here from the clip's metadata (no round trip): URLs in them are relative, so the console's
own sign-in (basic auth or the OIDC cookie) covers every segment request.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
import math
import os
import re
import time
from collections import OrderedDict

log = logging.getLogger("cvkit_console.clips")

CHUNK = 512 * 1024
SEGMENT = re.compile(r"(init\.mp4|seg\d{1,6}\.m4s)")
RENDITION = re.compile(r"[a-z][a-z0-9_-]{0,15}")
CONTENT_TYPE = {".mp4": "video/mp4", ".m4s": "video/iso.segment", ".m3u8": "application/vnd.apple.mpegurl"}


class EdgeError(Exception):
    """The edge box said no (Cvkit-Error), or sent something unusable."""


class DiskCache:
    """Files on disk, least recently used deleted beyond max_bytes. Names are hashes of the keys."""

    def __init__(self, root: str, max_bytes: int):
        self.root, self.max_bytes = root, max_bytes
        os.makedirs(root, exist_ok=True)
        self.files: OrderedDict[str, int] = OrderedDict()   # file name -> size, oldest first
        found = []
        for n in os.listdir(root):
            p = os.path.join(root, n)
            if n.endswith(".part"):
                try:
                    os.remove(p)
                except OSError:
                    pass
                continue
            try:
                st = os.stat(p)
            except OSError:
                continue
            found.append((st.st_mtime, n, st.st_size))
        for _, n, size in sorted(found):
            self.files[n] = size
        self.total = sum(self.files.values())
        self.hits = self.misses = 0
        self._evict()

    @staticmethod
    def name(key: str) -> str:
        ext = os.path.splitext(key)[1]
        return hashlib.sha256(key.encode()).hexdigest()[:40] + (ext if ext in CONTENT_TYPE else "")

    def get(self, key: str) -> str | None:
        n = self.name(key)
        if n not in self.files:
            self.misses += 1
            return None
        p = os.path.join(self.root, n)
        if not os.path.isfile(p):
            self.total -= self.files.pop(n)
            self.misses += 1
            return None
        self.files.move_to_end(n)
        self.hits += 1
        try:
            os.utime(p)       # survives a restart in the same order
        except OSError:
            pass
        return p

    def tmp(self, key: str) -> str:
        return os.path.join(self.root, f"{self.name(key)}.{os.getpid()}.{time.monotonic_ns()}.part")

    def commit(self, key: str, tmp: str) -> str:
        n = self.name(key)
        p = os.path.join(self.root, n)
        os.replace(tmp, p)
        self.total -= self.files.pop(n, 0)
        self.files[n] = os.path.getsize(p)
        self.total += self.files[n]
        self._evict(keep=n)
        return p

    def put(self, key: str, data: bytes) -> str:
        tmp = self.tmp(key)
        with open(tmp, "wb") as f:
            f.write(data)
        return self.commit(key, tmp)

    def _evict(self, keep: str = "") -> None:
        while self.total > self.max_bytes and self.files:
            n = next(iter(self.files))
            if n == keep and len(self.files) == 1:
                break                       # one file bigger than the cache: keep it until the next one
            if n == keep:
                self.files.move_to_end(n)
                continue
            self.total -= self.files.pop(n)
            try:
                os.remove(os.path.join(self.root, n))
            except OSError:
                pass

    def stats(self) -> dict:
        return {"files": len(self.files), "bytes": self.total, "max_bytes": self.max_bytes,
                "hits": self.hits, "misses": self.misses}


class ClipStore:
    """Clip files from edge boxes through the cache. ``request(subject, body, timeout)`` is a NATS request that
    returns the reply message (raising on no reply); a Cvkit-Error header raises EdgeError here."""

    def __init__(self, cache: DiskCache, request, inflight: int = 4, timeout: float = 15):
        self.cache, self.request, self.inflight, self.timeout = cache, request, max(1, inflight), timeout
        self._busy: dict[str, asyncio.Future] = {}

    async def _chunk(self, subject: str, file: str, offset: int) -> tuple[bytes, int]:
        m = await self.request(subject, {"file": file, "offset": offset}, self.timeout)
        h = m.headers or {}
        if h.get("Cvkit-Error"):
            raise EdgeError(h["Cvkit-Error"])
        try:
            total = int(h.get("Cvkit-Total", -1))
        except ValueError:
            total = -1
        if total < 0:
            raise EdgeError("no Cvkit-Total in the edge's reply")
        return m.data, total

    async def chunks(self, subject: str, file: str):
        """(total, bytes) in order: the first chunk, then the rest with up to ``inflight`` requests at a time."""
        first, total = await self._chunk(subject, file, 0)
        yield total, first
        if not first or len(first) >= total:
            return
        size = len(first)
        sem = asyncio.Semaphore(self.inflight)

        async def one(off: int) -> bytes:
            async with sem:
                data, _ = await self._chunk(subject, file, off)
                return data

        tasks = [asyncio.ensure_future(one(off)) for off in range(size, total, size)]
        try:
            got = size
            for t in tasks:
                data = await t
                if not data:
                    raise EdgeError("the edge sent an empty chunk before the end of the file")
                got += len(data)
                yield total, data
            if got != total:
                raise EdgeError(f"got {got} of {total} bytes")
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def stream(self, key: str, subject: str, file: str):
        """(total, bytes) of a clip file as it arrives, saved to the cache as it goes. A cached file is read from
        disk; one already being fetched is waited for, not fetched twice."""
        path = self.cache.get(key)
        if path is None and key in self._busy:
            path = await asyncio.shield(self._busy[key])
        if path is not None:
            total = os.path.getsize(path)
            with open(path, "rb") as f:
                while data := f.read(CHUNK):
                    yield total, data
            return
        fut = asyncio.get_running_loop().create_future()
        fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)   # read: no warning
        self._busy[key] = fut
        tmp = self.cache.tmp(key)
        try:
            with open(tmp, "wb") as out:
                async for total, data in self.chunks(subject, file):
                    out.write(data)
                    yield total, data
            fut.set_result(self.cache.commit(key, tmp))
        except BaseException as ex:
            if not fut.done():
                fut.set_exception(ex if isinstance(ex, Exception) else EdgeError("fetch cancelled"))
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        finally:
            self._busy.pop(key, None)

    async def get(self, key: str, subject: str, file: str) -> str:
        """The path of a cached clip file, fetched first if need be."""
        path = self.cache.get(key)
        if path is not None:
            return path
        if key in self._busy:
            return await asyncio.shield(self._busy[key])
        async for _ in self.stream(key, subject, file):
            pass
        path = self.cache.get(key)
        if path is None:      # evicted straight away (a file bigger than the whole cache): fetch it once more
            raise EdgeError("the clip cache is too small for this file")
        return path


# ---- playlists from the clip's metadata ------------------------------------------------------------------------
def renditions(meta: dict) -> list[dict]:
    """The clip's HLS renditions, lowest first, keeping only well-formed entries."""
    out = []
    for r in ((meta.get("hls") or {}).get("renditions") or []):
        if not isinstance(r, dict) or not RENDITION.fullmatch(str(r.get("name", ""))):
            continue
        segs = [s for s in r.get("segments") or [] if isinstance(s, dict) and SEGMENT.fullmatch(str(s.get("name", "")))
                and isinstance(s.get("duration"), (int, float))]
        if segs and isinstance(r.get("width"), int) and isinstance(r.get("height"), int):
            out.append({**r, "segments": segs})
    return sorted(out, key=lambda r: (r["width"] * r["height"], r.get("bandwidth", 0)))


def iso(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(t * 1000) % 1000:03d}Z"


def label(r: dict, top: bool) -> str:
    return f"{r['height']}p" + (" (full)" if top and r.get("name") == "main" else "")


def master_playlist(rends: list[dict]) -> str:
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-INDEPENDENT-SEGMENTS"]
    for r in rends:
        attrs = [f"BANDWIDTH={int(r.get('bandwidth') or 1)}"]
        if r.get("average_bandwidth"):
            attrs.append(f"AVERAGE-BANDWIDTH={int(r['average_bandwidth'])}")
        attrs.append(f"RESOLUTION={r['width']}x{r['height']}")
        if re.fullmatch(r"[A-Za-z0-9.]{1,40}", str(r.get("codecs", ""))):
            attrs.append(f'CODECS="{r["codecs"]}"')
        if isinstance(r.get("fps"), (int, float)) and r["fps"] > 0:
            attrs.append(f"FRAME-RATE={r['fps']:.3f}")
        lines += ["#EXT-X-STREAM-INF:" + ",".join(attrs), f"{r['name']}/index.m3u8"]
    return "\n".join(lines + [""])


def media_playlist(r: dict) -> str:
    segs = r["segments"]
    target = max(1, math.ceil(max(float(s["duration"]) for s in segs) - 1e-3))
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", f"#EXT-X-TARGETDURATION:{target}", "#EXT-X-MEDIA-SEQUENCE:0",
             "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-INDEPENDENT-SEGMENTS", '#EXT-X-MAP:URI="init.mp4"']
    for s in segs:
        if isinstance(s.get("start"), (int, float)):
            lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{iso(float(s['start']))}")
        lines += [f"#EXTINF:{float(s['duration']):.3f},", s["name"]]
    return "\n".join(lines + ["#EXT-X-ENDLIST", ""])
