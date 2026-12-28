"""Event search: the camera history behind one small ``Index`` interface, and the console's ``/api/search``.

Search is a cvkit+ cloud feature. Until that cloud exists it runs next to the hub on nas01 as a stand-in, and moving
it is a deployment change only: point ``CVKIT_SEARCH_URL`` (and the indexer's NATS URL) somewhere else.

  cvkit-indexer (indexer.py)   NATS streams -> ``Index.upsert``: one document per event, keyed on its event id
  cvkit-console                ``GET /api/search`` -> ``Index.search``: rows in the shape ``/api/events`` returns

Backends:
  OpenSearchIndex   OpenSearch 2.x (Apache-2.0) over HTTP, one index per kind and month (``cvkit-events-2026.12``,
                    ``cvkit-gates-2026.12``); retention deletes whole months. Plain aiohttp, no client library.
  MemoryIndex       in-process, for tests; the reference for what a query means (a SQLite FTS5 backend for the free
                    edition would follow the same rules)

Documents are built from partial updates that may arrive in any order (a start event, its end, its verdict, an alert,
the clip, a review mark), so every source writes its own fields and none overwrites another's. Images are never
indexed: only the text and numbers about them.

Environment (read by both services):
  CVKIT_SEARCH_URL        e.g. http://cvkit-search.cvkit:9200 (unset: search is off and the console hides the tab)
  CVKIT_SEARCH_USER / CVKIT_SEARCH_PASSWORD   basic auth, for an OpenSearch with its security plugin on (the cloud)
  CVKIT_SEARCH_PREFIX     index name prefix (default ``cvkit``)
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Protocol

import aiohttp

log = logging.getLogger("cvkit_search")

KINDS = ("events", "gates")
RETENTION_MONTHS = 13
MAX_PAGE = 200
# The text an event can be found by, best first: the vision model's sentence is the main free text.
TEXT_FIELDS = ("description^3", "detail^2", "subject^2", "alert_text", "review_note", "tags", "camera_name",
               "claim_label", "verdict_label", "others", "camera", "reason")
STATES = ("alert", "real", "rejected", "unverified", "hailo", "edge")


def month_of(ts) -> str | None:
    """``2026.12`` for an ISO time or epoch seconds (UTC)."""
    try:
        t = (dt.datetime.fromtimestamp(float(ts), dt.timezone.utc) if isinstance(ts, (int, float))
             else dt.datetime.fromisoformat(str(ts)))
    except (TypeError, ValueError, OverflowError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    t = t.astimezone(dt.timezone.utc)
    return f"{t.year:04d}.{t.month:02d}"


def oldest_kept(now: dt.datetime | None = None, months: int = RETENTION_MONTHS) -> str:
    """The oldest month still kept: with 13 months, in 2026.12 that's 2025.12 (this month and the 12 before it)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    n = now.year * 12 + now.month - 1 - (months - 1)
    return f"{n // 12:04d}.{n % 12 + 1:02d}"


@dataclass
class Op:
    """A partial document. ``month`` None: update the document wherever it is, and skip it if there is none."""
    kind: str                 # events | gates
    id: str
    month: str | None
    fields: dict


@dataclass
class Query:
    q: str = ""               # words; "quoted phrases" and -excluded words work on OpenSearch
    site: str = ""
    camera: str = ""
    label: str = ""           # the edge's label, the model's, or a family the model saw elsewhere in the frame
    state: str = ""           # alert | real (incl. alerted) | rejected | unverified | hailo | edge
    review: str = ""          # false_alarm | correct | none
    since: str = ""           # ISO times
    until: str = ""
    sites: set[str] | None = None   # only these sites (None: every site)
    page: int = 1
    size: int = 60
    sort: str = ""            # best | newest ("" = best when there are words, else newest)


@dataclass
class Result:
    docs: list[dict] = field(default_factory=list)
    total: int = 0


class Index(Protocol):
    async def ensure(self) -> None: ...
    async def upsert(self, ops: list[Op]) -> int: ...          # documents written
    async def search(self, q: Query) -> Result: ...
    async def count(self, kind: str = "events") -> int: ...
    async def drop_before(self, month: str) -> list[str]: ...  # whole months older than ``month``
    async def close(self) -> None: ...


# -- what a query means -----------------------------------------------------------------------------------------
def _labels(d: dict) -> set[str]:
    return {x for x in (d.get("claim_label"), d.get("verdict_label")) if x} | set(d.get("others") or [])


def _state_ok(d: dict, state: str) -> bool:
    if not state:
        return True
    if state == "alert":
        return bool(d.get("alert_rule"))
    if state == "real":
        return d.get("real") is True
    if state == "rejected":
        return d.get("real") is False
    if state == "hailo":
        return d.get("status") == "hailo" and d.get("real") is None
    if state == "edge":
        return not d.get("status")
    if state == "unverified":
        return bool(d.get("status")) and d.get("status") != "hailo" and d.get("real") is None
    return False


def _words(q: str) -> list[str]:
    return [w for w in re.findall(r"\w+", q.lower()) if w]


def matches(d: dict, q: Query) -> bool:
    """MemoryIndex's filter; OpenSearchIndex.body() says the same in the query DSL."""
    if q.sites is not None and d.get("site") not in q.sites:
        return False
    if (q.site and d.get("site") != q.site) or (q.camera and d.get("camera") != q.camera):
        return False
    if q.label and q.label not in _labels(d):
        return False
    if not _state_ok(d, q.state):
        return False
    rv = d.get("review_mark") or ""
    if q.review and not (rv == q.review or (q.review == "none" and not rv)):
        return False
    ts = d.get("ts") or ""
    if (q.since and ts < q.since) or (q.until and ts > q.until):
        return False
    if q.q:
        text = " ".join(str(v) for k in TEXT_FIELDS for v in _as_list(d.get(k.split("^")[0]))).lower()
        return all(w in text for w in _words(q.q))
    return True


def _as_list(v) -> list:
    return v if isinstance(v, list) else [] if v is None else [v]


def row(d: dict, reviews: dict | None = None, names_: dict | None = None) -> dict:
    """A search document as an /api/events row: the verified event (or the edge's start event), with its state,
    alert and review mark. The console's own review marks and camera names are fresher, so they win."""
    from .console import state_of   # here, not at the top: console imports this module
    from . import names
    src = dict(d.get("src_verified") or d.get("src_detect") or {"event_id": d.get("event_id"), "site": d.get("site"),
                                                               "camera": d.get("camera"), "ts": d.get("ts"),
                                                               "claim": {"label": d.get("claim_label", "")}})
    src.setdefault("claim", {})
    alert = d.get("alert_src")
    review = (reviews or {}).get(d.get("event_id")) if reviews is not None else None
    if review is None and d.get("review_mark") is not None:
        review = {"mark": d.get("review_mark") or "", "note": d.get("review_note") or "", "tags": d.get("tags") or []}
    out = {**src, "state": state_of(src, bool(alert)) if src.get("status") or alert or src.get("real") is not None
           else "edge", "alert": alert, "review": review}
    out["camera_name"] = names.label(names_ or {}, out.get("site", ""), out.get("camera", "")) \
        if names_ else d.get("camera_name") or out.get("camera", "")
    if d.get("clip_file"):
        out["clip_file"] = d["clip_file"]
    return out


def merge(old: dict, fields: dict) -> dict:
    return {**old, **fields}


class MemoryIndex:
    """Everything in a dict: for tests, and a small single-box install that doesn't need to keep history."""

    def __init__(self) -> None:
        self.docs: dict[str, dict[str, tuple[str, dict]]] = {k: {} for k in KINDS}   # kind -> id -> (month, doc)

    async def ensure(self) -> None:
        return None

    async def upsert(self, ops: list[Op]) -> int:
        n = 0
        for op in ops:
            have = self.docs[op.kind].get(op.id)
            if have is None and op.month is None:
                continue
            month = have[0] if have else op.month
            self.docs[op.kind][op.id] = (month, merge(have[1] if have else {}, op.fields))
            n += 1
        return n

    async def search(self, q: Query) -> Result:
        hits = [d for _, d in self.docs["events"].values() if matches(d, q)]
        words = _words(q.q)
        if words and (q.sort or "best") == "best":
            def score(d):
                desc = " ".join(str(d.get(k) or "") for k in ("description", "detail", "subject")).lower()
                return sum(desc.count(w) for w in words)
            hits.sort(key=lambda d: (score(d), d.get("ts") or ""), reverse=True)
        else:
            hits.sort(key=lambda d: d.get("ts") or "", reverse=True)
        size = max(1, min(q.size, MAX_PAGE))
        start = (max(1, q.page) - 1) * size
        return Result(docs=hits[start:start + size], total=len(hits))

    async def count(self, kind: str = "events") -> int:
        return len(self.docs[kind])

    async def drop_before(self, month: str) -> list[str]:
        gone = []
        for kind in KINDS:
            for m in sorted({mo for mo, _ in self.docs[kind].values() if mo and mo < month}):
                self.docs[kind] = {k: v for k, v in self.docs[kind].items() if v[0] != m}
                gone.append(f"{kind}-{m}")
        return gone

    async def close(self) -> None:
        return None


# -- OpenSearch ---------------------------------------------------------------------------------------------------
_KW = {"type": "keyword"}
_TEXT = {"type": "text", "analyzer": "english"}
_TEXT_KW = {"type": "text", "analyzer": "english", "fields": {"raw": {"type": "keyword", "ignore_above": 256}}}
_OFF = {"type": "object", "enabled": False}
MAPPINGS = {
    # dynamic false: fields not listed here stay in _source but aren't indexed (src_* hold whole event documents)
    "events": {"dynamic": False, "properties": {
        "event_id": _KW, "site": _KW, "camera": _KW, "camera_name": _TEXT_KW, "edge": _KW,
        "ts": {"type": "date"}, "last_seen": {"type": "date"}, "duration_s": {"type": "float"},
        "claim_label": _KW, "verdict_label": _KW, "others": _KW, "confidence": {"type": "float"},
        "verdict_confidence": {"type": "float"}, "people": {"type": "integer"},
        "real": {"type": "boolean"}, "status": _KW, "reason": _TEXT,
        "description": _TEXT, "detail": _TEXT, "subject": _TEXT_KW, "model": _KW, "cost": {"type": "float"},
        "alert_rule": _KW, "alert_text": _TEXT,
        "review_mark": _KW, "review_note": _TEXT, "tags": _TEXT_KW,
        "bbox": {"type": "float", "index": False}, "box_area": {"type": "float"}, "box_where": _KW,
        "mv_travel": {"type": "float"}, "mv_eff": {"type": "float"}, "mv_sway": {"type": "float"},
        "clip_file": {"type": "keyword", "index": False},
        "src_verified": _OFF, "src_detect": _OFF, "alert_src": _OFF}},
    "gates": {"dynamic": False, "properties": {
        "site": _KW, "camera": _KW, "edge": _KW, "ts": {"type": "date"}, "closed": {"type": "date"},
        "open_s": {"type": "float"}, "mode": _KW, "mv_frames": {"type": "integer"},
        "mv_max_travel": {"type": "float"}, "mv_max_travel_blob": {"type": "float"},
        "mv_mean_sway": {"type": "float"}, "mv_mean_jitter": {"type": "float"}}},
}


class SearchUnavailable(RuntimeError):
    pass


class OpenSearchIndex:
    def __init__(self, url: str, prefix: str = "cvkit", user: str = "", password: str = "", timeout: float = 20):
        self.url = url.rstrip("/")
        self.prefix = prefix
        self.auth = aiohttp.BasicAuth(user, password) if user else None
        self.timeout = aiohttp.ClientTimeout(total=timeout)
        self.http: aiohttp.ClientSession | None = None

    def name(self, kind: str, month: str) -> str:
        return f"{self.prefix}-{kind}-{month}"

    def pattern(self, kind: str) -> str:
        return f"{self.prefix}-{kind}-*"

    async def _req(self, method: str, path: str, body=None, ndjson: str | None = None, ok=(200, 201)) -> dict:
        if self.http is None:
            self.http = aiohttp.ClientSession(timeout=self.timeout, auth=self.auth)
        kw: dict = {}
        if ndjson is not None:
            kw = {"data": ndjson.encode(), "headers": {"Content-Type": "application/x-ndjson"}}
        elif body is not None:
            kw = {"json": body}
        try:
            async with self.http.request(method, self.url + path, **kw) as r:
                text = await r.text()
                if r.status not in ok:
                    raise SearchUnavailable(f"{method} {path}: HTTP {r.status} {text[:300]}")
                return json.loads(text) if text else {}
        except aiohttp.ClientError as ex:
            raise SearchUnavailable(f"{method} {path}: {type(ex).__name__}") from ex

    async def ensure(self) -> None:
        """Index templates: one shard, no replicas (a single node), and the mappings above."""
        for kind in KINDS:
            await self._req("PUT", f"/_index_template/{self.prefix}-{kind}", {
                "index_patterns": [self.pattern(kind)], "priority": 100,
                "template": {"settings": {"number_of_shards": 1, "number_of_replicas": 0, "refresh_interval": "5s"},
                             "mappings": MAPPINGS[kind]}})

    async def locate(self, kind: str, ids: list[str]) -> dict[str, str]:
        """Which monthly index holds each of these documents."""
        if not ids:
            return {}
        # a search sees only refreshed documents: refresh first, or one written a moment ago isn't found (rare: the
        # indexer knows the month of every event it has seen since it started)
        await self._req("POST", f"/{self.pattern(kind)}/_refresh?ignore_unavailable=true&allow_no_indices=true")
        r = await self._req("POST", f"/{self.pattern(kind)}/_search?ignore_unavailable=true&allow_no_indices=true",
                            {"size": len(ids), "_source": False, "query": {"ids": {"values": ids}}})
        return {h["_id"]: h["_index"] for h in r.get("hits", {}).get("hits", [])}

    async def upsert(self, ops: list[Op]) -> int:
        if not ops:
            return 0
        where: dict[tuple[str, str], str] = {}
        for kind in KINDS:
            loose = list({op.id for op in ops if op.kind == kind and op.month is None})
            for i in range(0, len(loose), 500):
                for id_, idx in (await self.locate(kind, loose[i:i + 500])).items():
                    where[(kind, id_)] = idx
        lines = []
        for op in ops:
            idx = self.name(op.kind, op.month) if op.month else where.get((op.kind, op.id))
            if not idx:
                continue
            lines.append(json.dumps({"update": {"_index": idx, "_id": op.id, "retry_on_conflict": 3}}))
            lines.append(json.dumps({"doc": op.fields, "doc_as_upsert": op.month is not None}))
        if not lines:
            return 0
        r = await self._req("POST", "/_bulk", ndjson="\n".join(lines) + "\n")
        n = 0
        for item in r.get("items", []):
            res = item.get("update", {})
            if res.get("status", 500) < 300:
                n += 1
            elif res.get("status") != 404:   # 404: an update for a document that isn't indexed (yet); skip it
                log.warning("index %s/%s: %s", res.get("_index"), res.get("_id"), str(res.get("error"))[:300])
        return n

    def body(self, q: Query) -> dict:
        must, flt, must_not = [], [], []
        if q.sites is not None:
            flt.append({"terms": {"site": sorted(q.sites)}})
        if q.site:
            flt.append({"term": {"site": q.site}})
        if q.camera:
            flt.append({"term": {"camera": q.camera}})
        if q.label:
            flt.append({"bool": {"should": [{"term": {f: q.label}} for f in ("claim_label", "verdict_label", "others")],
                                 "minimum_should_match": 1}})
        st = q.state
        if st == "alert":
            flt.append({"exists": {"field": "alert_rule"}})
        elif st == "real":
            flt.append({"term": {"real": True}})
        elif st == "rejected":
            flt.append({"term": {"real": False}})
        elif st == "hailo":
            flt.append({"term": {"status": "hailo"}})
            must_not.append({"exists": {"field": "real"}})
        elif st == "edge":
            must_not.append({"exists": {"field": "status"}})
        elif st == "unverified":
            flt.append({"exists": {"field": "status"}})
            must_not += [{"term": {"status": "hailo"}}, {"exists": {"field": "real"}}]
        elif st:
            flt.append({"ids": {"values": []}})   # an unknown state matches nothing
        if q.review == "none":
            must_not.append({"exists": {"field": "review_mark"}})   # the indexer stores no mark as null
        elif q.review:
            flt.append({"term": {"review_mark": q.review}})
        rng = {k: v for k, v in (("gte", q.since), ("lte", q.until)) if v}
        if rng:
            flt.append({"range": {"ts": rng}})
        if q.q.strip():
            must.append({"simple_query_string": {"query": q.q, "fields": list(TEXT_FIELDS), "default_operator": "and"}})
        size = max(1, min(q.size, MAX_PAGE))
        best = (q.sort or ("best" if q.q.strip() else "newest")) == "best" and q.q.strip()
        return {"query": {"bool": {"must": must or [{"match_all": {}}], "filter": flt, "must_not": must_not}},
                "sort": (["_score"] if best else []) + [{"ts": {"order": "desc", "unmapped_type": "date"}}],
                "from": (max(1, q.page) - 1) * size, "size": size, "track_total_hits": True}

    async def search(self, q: Query) -> Result:
        r = await self._req("POST", f"/{self.pattern('events')}/_search?ignore_unavailable=true&allow_no_indices=true",
                            self.body(q))
        hits = r.get("hits", {})
        return Result(docs=[h["_source"] for h in hits.get("hits", [])], total=(hits.get("total") or {}).get("value", 0))

    async def count(self, kind: str = "events") -> int:
        r = await self._req("GET", f"/{self.pattern(kind)}/_count?ignore_unavailable=true&allow_no_indices=true")
        return int(r.get("count", 0))

    async def drop_before(self, month: str) -> list[str]:
        r = await self._req("GET", f"/_cat/indices/{self.prefix}-*?format=json&h=index", ok=(200, 404))
        gone = []
        for it in r if isinstance(r, list) else []:
            m = re.fullmatch(rf"{re.escape(self.prefix)}-({'|'.join(KINDS)})-(\d{{4}}\.\d{{2}})", it.get("index", ""))
            if m and m.group(2) < month:
                await self._req("DELETE", "/" + it["index"])
                gone.append(it["index"])
        return gone

    async def close(self) -> None:
        if self.http is not None:
            await self.http.close()
            self.http = None


def from_env(env=os.environ) -> OpenSearchIndex | None:
    url = env.get("CVKIT_SEARCH_URL", "").strip()
    if not url:
        return None
    return OpenSearchIndex(url, prefix=env.get("CVKIT_SEARCH_PREFIX", "cvkit") or "cvkit",
                           user=env.get("CVKIT_SEARCH_USER", ""), password=env.get("CVKIT_SEARCH_PASSWORD", ""))


# -- the console's routes -----------------------------------------------------------------------------------------
def query_from(params, sites: set[str] | None) -> Query:
    def num(k, default):
        try:
            return int(params.get(k, default))
        except (TypeError, ValueError):
            return default
    return Query(q=params.get("q", "").strip()[:200], site=params.get("site", ""), camera=params.get("camera", ""),
                 label=params.get("label", ""), state=params.get("state", params.get("status", "")),
                 review=params.get("review", ""), since=params.get("from", params.get("since", "")),
                 until=params.get("to", params.get("until", "")), sites=sites, page=max(1, num("page", 1)),
                 size=max(1, min(num("limit", 60), MAX_PAGE)), sort=params.get("sort", ""))


def visible_sites(console, req) -> set[str] | None:
    """The sites this person may see on this console: the console's own list (config + Admin tab), narrowed by
    [auth.users] sites; None when neither limits it. The same rule /api/events applies."""
    shown = set(console.index.sites) if console.index.sites else None
    mine = console.user_sites(req)
    if shown is None:
        return mine
    return shown if mine is None else shown & mine


def add_routes(r, console, index: Index | None) -> None:
    """``GET /api/search`` and ``/api/search/status``; both 404 when search isn't set up (the page hides its tab)."""
    from aiohttp import web

    def off():
        return web.HTTPNotFound(text="search isn't set up on this console (CVKIT_SEARCH_URL)")

    @r.get("/api/search/status")
    async def search_status(_):
        if index is None:
            raise off()
        try:
            return web.json_response({"enabled": True, "events": await index.count("events")})
        except SearchUnavailable as ex:
            log.warning("search status: %s", ex)
            raise web.HTTPServiceUnavailable(text="the search index isn't answering")

    @r.get("/api/search")
    async def search(req):
        if index is None:
            raise off()
        q = query_from(req.query, visible_sites(console, req))
        try:
            res = await index.search(q)
        except SearchUnavailable as ex:
            log.warning("search: %s", ex)
            raise web.HTTPServiceUnavailable(text="the search index isn't answering")
        rows = [row(d, console.reviews, console.names) for d in res.docs]
        return web.json_response({"events": rows, "total": res.total, "page": q.page,
                                  "more": q.page * q.size < res.total})
