"""Sites: the console's site list, the files a new site's edge box needs, and the hub's DETECT stream sources.

A hub runs NATS with a leaf-node listener, a console and a verifier. Each extra site is either

  a) another cvkit-detect beside the hub's, connected to the hub's NATS (when the hub can reach its cameras).
     It writes into the hub's own EDGE_DETECT stream, so the hub's DETECT stream needs nothing new; or
  b) cvkit-detect on its own box (Docker, or a Pi with a Hailo). Its NATS has a JetStream domain named after the
     site and a leaf link to the hub, and the hub's DETECT stream sources that box's EDGE_DETECT through
     ``$JS.<domain>.API``.

The site list is the console config's ``sites`` merged with NATS KV ``cvkit_sites`` (one key per site, written by
the Admin tab), so a site added there shows without a restart. docs/deployment/adding-a-site.md is the runbook.

Nothing here talks to NATS except ``SiteStore`` and ``StreamSources``; the rest is pure and unit-tested.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass, field

NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
HOSTPORT = re.compile(r"[A-Za-z0-9.-]{1,253}(:[0-9]{1,5})?")
LABELS = ("person", "car", "truck", "bus", "motorcycle", "bicycle", "dog", "cat")
BACKENDS = ("onnx", "hailo")
MODES = ("leaf", "beside")
BUCKET = "cvkit_sites"
EDGE_STREAM = "EDGE_DETECT"
DEFAULT_IMAGE = "ghcr.io/cvkitio/cvkit-detect:<tag>"   # pin a release; [console] detect_image sets it per hub


def api_prefix(domain: str) -> str:
    return f"$JS.{domain}.API"


# -- the site list ---------------------------------------------------------------------------------------
def merged(config_sites: list[str], kv: dict[str, dict]) -> list[str]:
    """Every configured site: the config's ``sites`` and the KV ones, config order first."""
    out = list(dict.fromkeys(config_sites))
    out += sorted(s for s in kv if s not in out)
    return out


def allowed(config_sites: list[str], kv: dict[str, dict]) -> set[str]:
    """The sites this console shows. An empty config list means every site, and adding one in the Admin tab must
    not turn that into a filter; a non-empty one is a filter, and sites added in the Admin tab join it."""
    return set(config_sites) | set(kv) if config_sites else set()


@dataclass
class SiteRequest:
    """What the Add site form sends."""
    name: str
    domain: str = ""                  # JetStream domain of the site's NATS (default: the name)
    mode: str = "leaf"                # leaf (option b, own box) | beside (option a, next to the hub's detector)
    edge: str = ""                    # the edge box's name in heartbeats (default: <name>-edge)
    hub: str = "hub.example:7422"     # the hub's leaf listener, host[:port]
    hub_nats: str = "nats://cvkit-detect-nats.cvkit-detect:4222"   # option a: the hub's NATS as the detector sees it
    cidrs: list[str] = field(default_factory=list)
    cameras: list[dict] = field(default_factory=list)   # [{"name", "url"}]; url may use ${CAMERA_USER}/${CAMERA_PASS}
    backend: str = "onnx"
    labels: list[str] = field(default_factory=lambda: ["person", "car", "truck"])
    image: str = DEFAULT_IMAGE

    @classmethod
    def parse(cls, body: dict) -> "SiteRequest":
        """Validate the form; raises ValueError with a message for the person filling it in."""
        name = str(body.get("name", "")).strip()
        if not NAME.fullmatch(name):
            raise ValueError("site name: 1-64 letters, digits, - and _ (it becomes part of the NATS subjects)")
        domain = str(body.get("domain") or name).strip()
        if not NAME.fullmatch(domain):
            raise ValueError("JetStream domain: 1-64 letters, digits, - and _")
        mode = str(body.get("mode") or "leaf")
        if mode not in MODES:
            raise ValueError(f"mode must be one of {', '.join(MODES)}")
        edge = str(body.get("edge") or f"{name}-edge").strip()
        if not NAME.fullmatch(edge):
            raise ValueError("edge name: 1-64 letters, digits, - and _")
        hub = str(body.get("hub") or cls.hub).strip()
        if hub.startswith(("nats-leaf://", "nats://")):
            hub = hub.split("://", 1)[1]
        if "@" in hub or not HOSTPORT.fullmatch(hub):
            raise ValueError("hub leaf address: host or host:port, with no user or password (those go in leaf.env)")
        if ":" not in hub:
            hub += ":7422"
        hub_nats = str(body.get("hub_nats") or cls.hub_nats).strip()
        if "@" in hub_nats:
            raise ValueError("hub NATS URL: no credentials in it")
        cidrs = body.get("cidrs") or []
        if isinstance(cidrs, str):
            cidrs = [c for c in re.split(r"[\s,]+", cidrs) if c]
        import ipaddress
        for c in cidrs:
            try:
                ipaddress.ip_network(c, strict=False)
            except ValueError:
                raise ValueError(f"camera subnet {c!r} isn't a network like 10.0.20.0/24") from None
        cameras = body.get("cameras") or []
        if isinstance(cameras, str):
            cameras = parse_camera_lines(cameras)
        for cam in cameras:
            if not NAME.fullmatch(str(cam.get("name", ""))):
                raise ValueError(f"camera name {cam.get('name')!r}: letters, digits, - and _")
            url = str(cam.get("url", ""))
            if not url.startswith(("rtsp://", "rtsps://")):
                raise ValueError(f"camera {cam['name']}: the URL must start with rtsp://")
            if inline_secret(url):
                raise ValueError(f"camera {cam['name']}: put the login in cameras.env and write the URL as "
                                 "rtsp://${CAMERA_USER}:${CAMERA_PASS}@<address>/<path>")
        if not cidrs and not cameras:
            raise ValueError("give a camera subnet to scan, or a camera list")
        backend = str(body.get("backend") or "onnx")
        if backend not in BACKENDS:
            raise ValueError(f"model backend must be one of {', '.join(BACKENDS)}")
        labels = body.get("labels") or ["person", "car", "truck"]
        if isinstance(labels, str):
            labels = [x for x in re.split(r"[\s,]+", labels) if x]
        bad = [x for x in labels if x not in LABELS]
        if bad or not labels:
            raise ValueError(f"labels: choose from {', '.join(LABELS)}")
        image = str(body.get("image") or DEFAULT_IMAGE).strip()
        if not re.fullmatch(r"[A-Za-z0-9./:_@<>-]{1,200}", image):
            raise ValueError("image: a Docker image reference like ghcr.io/cvkitio/cvkit-detect:<tag>")
        return cls(name=name, domain=domain, mode=mode, edge=edge, hub=hub, hub_nats=hub_nats, cidrs=list(cidrs),
                   cameras=[{"name": c["name"], "url": c["url"]} for c in cameras], backend=backend,
                   labels=list(dict.fromkeys(labels)), image=image)


def parse_camera_lines(text: str) -> list[dict]:
    """One camera per line, ``<name> <rtsp url>``; blank lines and # comments are skipped."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) != 2:
            raise ValueError(f"camera line {line!r}: write <name> <rtsp url>")
        out.append({"name": parts[0], "url": parts[1]})
    return out


def inline_secret(url: str) -> bool:
    """True if an RTSP URL carries a password that isn't a ${VAR} placeholder."""
    m = re.match(r"^[a-z]+://([^@/]*)@", url)
    if not m:
        return False
    cred = m.group(1)
    return ":" in cred and not re.fullmatch(r"(\$\{[A-Z_][A-Z0-9_]*\}|[^:]*):\$\{[A-Z_][A-Z0-9_]*\}", cred)


def q(s: str) -> str:
    """A TOML / NATS-config basic string."""
    return json.dumps(s)


# -- what the new site's edge box needs --------------------------------------------------------------------
def detect_toml(r: SiteRequest) -> str:
    lines = [f"# /etc/cvkit/detect.toml for site {r.name} (made by cvkit-console's Add site; no secrets in it)",
             f"site = {q(r.name)}", f"edge = {q(r.edge)}", "", "[nats]"]
    if r.mode == "leaf":
        lines += ['url = "nats://127.0.0.1:4222"        # this box\'s own NATS, a leaf node of the hub',
                  "embedded = false                     # the container (or the Pi\'s nats-server) runs it"]
    else:
        lines += [f"url = {q(r.hub_nats)}   # the hub's NATS: events go into its EDGE_DETECT stream",
                  "embedded = false"]
    lines += ["", "[model]"]
    if r.backend == "onnx":
        lines += ['backend = "onnx"', 'onnx_model = "/opt/cvkit/models/yolox_tiny.onnx"   # CPU; yolox_s.onnx is '
                  "more accurate and ~4x slower", 'onnx_format = "yolox"', 'onnx_providers = ["CPU"]', "slots = 2"]
    else:
        lines += ['backend = "hailo"', 'hef = "/usr/share/hailo-models/yolov8s_h8l.hef"   # Hailo-8: yolov8s_h8.hef']
    lines += ["", "[gate]", 'mode = "on"', "", "[clips]",
              f"dir = {q('/data/clips' if r.backend == 'onnx' else '/var/lib/cvkit/clips')}", "",
              "[events]", f"labels = [{', '.join(q(x) for x in r.labels)}]", "min_confidence = 0.5"]
    if r.cidrs:
        lines += ["", "# Find the cameras at every start: Hikvision (ISAPI) and Axis (VAPIX) on these subnets, with the",
                  "# login from cameras.env (CAMERA_USER, CAMERA_PASS).", "[discover]",
                  f"cidrs = [{', '.join(q(c) for c in r.cidrs)}]", "onvif = false", "fps = 10"]
    for c in r.cameras:
        lines += ["", "[[camera]]", f"name = {q(c['name'])}", f"url = {q(c['url'])}", "fps = 10"]
    return "\n".join(lines) + "\n"


def nats_conf(r: SiteRequest) -> str:
    return "\n".join([
        f"# /etc/cvkit/nats.conf for site {r.name}: its own JetStream domain, and a leaf link to the hub.",
        "# LEAF_URL comes from the environment (leaf.env, mode 600), so the password is never in this file.",
        "# Events stay on this box and reach the hub through its DETECT stream (it sources this box's",
        "# EDGE_DETECT over the link), so they don't also cross live: deny events and snapshots both ways.",
        f"server_name: {q('cvkit-' + r.name)}",
        f"jetstream {{ domain: {q(r.domain)} }}",
        "leafnodes {",
        "  remotes [{",
        "    urls: [$LEAF_URL]",
        '    deny_imports: ["events.>", "snapshots.>"]',
        '    deny_exports: ["events.>", "snapshots.>"]',
        "  }]",
        "}",
    ]) + "\n"


def docker_run(r: SiteRequest) -> str:
    return "\n".join([
        "sudo docker run -d --name cvkit-detect --restart unless-stopped --network host \\",
        "  -v /etc/cvkit:/config:ro -v /var/lib/cvkit:/data \\",
        "  --env-file /etc/cvkit/cameras.env --env-file /etc/cvkit/leaf.env \\",
        '  -e NATS_ARGS="-c /config/nats.conf" \\',
        f"  {r.image}",
    ]) + "\n"


def secret_steps(r: SiteRequest) -> str:
    hub = r.hub
    lines = [
        "# On the edge box. The secrets go from 1Password straight into mode-600 files; nothing is echoed.",
        "sudo install -d -m 755 /etc/cvkit && sudo install -d -m 750 /var/lib/cvkit",
        "umask 077",
    ]
    if r.mode == "leaf":
        lines += [
            "# The hub's leaf password (the same item the hub's NATS_LEAF_PASSWORD Secret was made from).",
            "# URL-encode it if it has characters like @ : / in it.",
            'LEAF_PW=$(op read "op://<vault>/<hub leaf item>/password")',
            f"printf 'LEAF_URL=nats-leaf://leaf:%s@{hub}\\n' \"$LEAF_PW\" | sudo tee /etc/cvkit/leaf.env >/dev/null",
            "unset LEAF_PW",
        ]
    lines += [
        "# The cameras' login (one account on every camera at the site).",
        "printf 'CAMERA_USER=%s\\nCAMERA_PASS=%s\\n' \\",
        '  "$(op read "op://<vault>/<camera item>/username")" "$(op read "op://<vault>/<camera item>/password")" \\',
        "  | sudo tee /etc/cvkit/cameras.env >/dev/null",
        "sudo chmod 600 /etc/cvkit/*.env",
        "sudo ls -l /etc/cvkit     # expect -rw------- root root on cameras.env" + (" and leaf.env" if r.mode == "leaf" else ""),
        "# No op on the edge box? Make the files on a machine that has it and copy them over (scp), then chmod 600.",
    ]
    return "\n".join(lines) + "\n"


def hub_steps(r: SiteRequest) -> str:
    if r.mode == "beside":
        return ("# Option a: the detector writes into the hub's own EDGE_DETECT stream, which DETECT already sources.\n"
                f"# Only the console's site list changes: the Add button does it (KV {BUCKET}), or add {q(r.name)}\n"
                "# to [console] sites in the config.\n")
    return "\n".join([
        f"# What the Add button does on the hub, if you'd rather do it by hand: source the site's EDGE_DETECT",
        f"# into DETECT, and add the site to the console's list (KV {BUCKET}, or [console] sites).",
        "# the domains DETECT sources now (bare names, as hub-streams.sh wants them):",
        "nats --js-domain hub stream info DETECT -j \\",
        "  | jq -r '.config.sources[].external.api // empty | capture(\"^\\\\$JS\\\\.(?<d>[^.]+)\\\\.API$\").d'",
        f"sh components/detect/deploy/hub-streams.sh --local <those domains> {r.domain}",
    ]) + "\n"


def generate(r: SiteRequest) -> dict:
    """Everything the Add site form shows, ready to copy."""
    files = [{"name": "detect.toml", "path": "/etc/cvkit/detect.toml", "mode": "644", "text": detect_toml(r)}]
    if r.mode == "leaf":
        files.append({"name": "nats.conf", "path": "/etc/cvkit/nats.conf", "mode": "644", "text": nats_conf(r)})
    if r.mode == "leaf" and r.backend == "onnx":
        run = docker_run(r)
    elif r.mode == "leaf":
        run = ("# Pi 5 + Hailo: install cvkit-detect with components/detect/INSTALL.md (\"Raspberry Pi 5 + Hailo\"),\n"
               "# use nats.conf above as the box's nats-server config (/etc/nats-server.conf), and give nats-server\n"
               "# LEAF_URL from leaf.env:  sudo systemctl edit nats-server  ->  [Service] EnvironmentFile=/etc/cvkit/leaf.env\n"
               "sudo systemctl restart nats-server cvkit-detect\n")
    else:
        run = ("# Option a: run it like the hub's own detector (same cluster), with this detect.toml and the\n"
               "# cameras Secret (CAMERA_USER, CAMERA_PASS). See components/detect/deploy/k8s/cvkit-detect.yaml.\n")
    return {"site": r.name, "domain": r.domain, "mode": r.mode, "files": files, "secrets": secret_steps(r),
            "run": run, "hub": hub_steps(r),
            "verify": verify_steps(r)}


def verify_steps(r: SiteRequest) -> str:
    lines = ["# On the edge box:"]
    if r.mode == "leaf" and r.backend == "onnx":
        lines += ["sudo docker logs --tail 50 cvkit-detect | grep -Ei 'leafnode|camera|error'",
                  "#   expect: 'Leafnode connection created' and one 'playing' per camera within a minute"]
    lines += ["# On the hub (nats CLI):",
              f"nats sub 'edge.status.{r.name}.>' --count 1          # a heartbeat within 30 s",
              f"nats --js-domain {r.domain} stream info {EDGE_STREAM}     # the site's own stream answers over the link"
              if r.mode == "leaf" else "",
              "nats --js-domain hub stream info DETECT -j | jq '.sources[] | {name, external, lag, active}'"]
    return "\n".join(x for x in lines if x) + "\n"


# -- the hub's DETECT stream sources -------------------------------------------------------------------------
def source_domain(src: dict) -> str | None:
    """The JetStream domain a stream source comes from, or None for a local one."""
    api = ((src or {}).get("external") or {}).get("api") or ""
    m = re.fullmatch(r"\$JS\.([^.]+)\.API", api)
    return m.group(1) if m else None


def merge_source(config: dict, domain: str, stream: str = EDGE_STREAM) -> tuple[dict, bool]:
    """DETECT's config with ``stream`` sourced from ``domain`` added; (config, changed). Never drops a source."""
    srcs = list(config.get("sources") or [])
    if any(s.get("name") == stream and source_domain(s) == domain for s in srcs):
        return config, False
    srcs.append({"name": stream, "external": {"api": api_prefix(domain)}})
    return {**config, "sources": srcs}, True


def drop_source(config: dict, domain: str, stream: str = EDGE_STREAM) -> tuple[dict, bool]:
    srcs = list(config.get("sources") or [])
    keep = [s for s in srcs if not (s.get("name") == stream and source_domain(s) == domain)]
    return ({**config, "sources": keep}, True) if len(keep) != len(srcs) else (config, False)


def new_detect_config(domain: str | None, local: bool) -> dict:
    """DETECT as components/detect/deploy/hub-streams.sh makes it, for a hub that doesn't have one yet."""
    srcs = ([{"name": EDGE_STREAM}] if local else []) + (
        [{"name": EDGE_STREAM, "external": {"api": api_prefix(domain)}}] if domain else [])
    return {"name": "DETECT", "description": "cvkit-detect events and snapshots from every edge box",
            "subjects": [], "sources": srcs, "retention": "limits", "storage": "file", "discard": "old",
            "max_age": 30 * 86400 * 1_000_000_000, "max_bytes": 8 * 1024 ** 3, "allow_direct": True,
            "num_replicas": 1}


def source_states(info: dict) -> dict[str | None, dict]:
    """Per source domain (None = local), from raw stream info: lag (messages behind) and seconds since the hub last
    heard from it (``active`` is in nanoseconds, -1 or absent when never)."""
    out: dict[str | None, dict] = {}
    for s in info.get("sources") or []:
        act = s.get("active")
        out[source_domain(s)] = {"lag": s.get("lag"),
                                 "active_s": round(act / 1e9, 1) if isinstance(act, (int, float)) and act >= 0 else None,
                                 "error": (s.get("error") or {}).get("description")}
    return out


def leaf_state(src: dict | None, leaf_names: set[str], server_name: str, stale_s: float = 120) -> str:
    """up | down | unknown for one leaf site: the NATS monitor's leaf list if we have it, else the DETECT source."""
    if leaf_names:
        return "up" if server_name in leaf_names else "down"
    if not src:
        return "unknown"
    if src.get("error"):
        return "down"
    a = src.get("active_s")
    return "up" if a is not None and a <= stale_s else "down" if a is not None else "unknown"


# -- NATS -----------------------------------------------------------------------------------------------------
class SiteStore:
    """KV ``cvkit_sites``: one key per site added from the Admin tab."""

    def __init__(self, kv):
        self.kv = kv

    @classmethod
    async def open(cls, js, bucket: str = BUCKET) -> "SiteStore":
        try:
            kv = await js.key_value(bucket)
        except Exception:  # noqa: BLE001
            kv = await js.create_key_value(bucket=bucket, history=5, description="cvkit-console sites (Admin tab)")
        return cls(kv)

    async def load(self) -> dict[str, dict]:
        try:
            keys = await self.kv.keys()
        except Exception:  # noqa: BLE001  empty bucket
            return {}
        out = {}
        for k in keys:
            try:
                out[k] = json.loads((await self.kv.get(k)).value)
            except Exception:  # noqa: BLE001  deleted meanwhile
                continue
        return out

    async def put(self, rec: dict) -> None:
        await self.kv.put(rec["name"], json.dumps(rec).encode())

    async def delete(self, name: str) -> None:
        await self.kv.delete(name)


def record(r: SiteRequest, by: str = "") -> dict:
    return {"name": r.name, "domain": r.domain if r.mode == "leaf" else "", "mode": r.mode, "edge": r.edge,
            "server_name": f"cvkit-{r.name}" if r.mode == "leaf" else "",
            "added": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "by": by}


class StreamSources:
    """Read and change the hub's DETECT sources with raw JetStream API requests, so the stream's whole config goes
    back as the server sent it (nats-py's dataclasses drop source fields such as ``external`` on the way in)."""

    def __init__(self, nc, stream: str = "DETECT", prefix: str = "$JS.API", timeout: float = 5):
        self.nc, self.stream, self.prefix, self.timeout = nc, stream, prefix, timeout

    async def _api(self, verb: str, body: dict | None = None) -> dict:
        m = await self.nc.request(f"{self.prefix}.STREAM.{verb}.{self.stream}",
                                  json.dumps(body).encode() if body is not None else b"", timeout=self.timeout)
        d = json.loads(m.data)
        if d.get("error"):
            raise LookupError(d["error"].get("description") or str(d["error"]))
        return d

    async def info(self) -> dict | None:
        try:
            return await self._api("INFO")
        except LookupError as ex:
            if "not found" in str(ex):
                return None
            raise

    async def add(self, domain: str) -> str:
        """Source the site's EDGE_DETECT; returns "added", "already there" or "created DETECT"."""
        info = await self.info()
        if info is None:
            local = await self._has_local()
            await self._api("CREATE", new_detect_config(domain, local))
            return "created DETECT"
        cfg, changed = merge_source(info["config"], domain)
        if not changed:
            return "already there"
        await self._api("UPDATE", cfg)
        return "added"

    async def remove(self, domain: str) -> bool:
        info = await self.info()
        if info is None:
            return False
        cfg, changed = drop_source(info["config"], domain)
        if changed:
            await self._api("UPDATE", cfg)
        return changed

    async def _has_local(self) -> bool:
        try:
            m = await self.nc.request(f"{self.prefix}.STREAM.INFO.{EDGE_STREAM}", b"", timeout=self.timeout)
            return not json.loads(m.data).get("error")
        except Exception:  # noqa: BLE001
            return False
