"""Find the cameras on a network and write their [[camera]] blocks, so nobody types RTSP URLs.

Two ways to find candidates, then one way to confirm them:

1. **ONVIF WS-Discovery** (multicast probe to 239.255.255.250:3702). Most IP cameras answer, but
   multicast stays inside one network segment, so it only finds cameras on the same VLAN as the box.
2. **Subnet scan** of the ranges you give (``--cidr``): anything with RTSP (554) open. This works
   across routed VLANs, which is the usual case for a camera network.

Each candidate's maker is identified over HTTP (Axis VAPIX, Hikvision ISAPI, else RTSP paths that
Tapo and other ONVIF cameras use). Then the sub-stream URL is confirmed with an RTSP DESCRIBE
(Basic or Digest auth), which also gives the codec. Only confirmed streams are written.

Credentials never go into the generated config. URLs are written with ``${CAMERA_USER}`` and
``${CAMERA_PASS}`` placeholders, which config.load expands from the environment (a Kubernetes
Secret, a systemd EnvironmentFile, or ``op run``).

    CAMERA_USER=... CAMERA_PASS=... python -m cvkit_detect.discover --cidr 192.168.1.0/24 > cameras.toml

or, in detect.toml, let the service discover at every start:

    [discover]
    cidrs = ["192.168.1.0/24"]
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures as cf
import hashlib
import ipaddress
import logging
import os
import re
import socket
import sys
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

USER_VAR, PASS_VAR = "CAMERA_USER", "CAMERA_PASS"


@dataclass
class DiscoverConfig:
    cidrs: list[str] = field(default_factory=list)   # ranges to scan for RTSP
    onvif: bool = True                                # also send a WS-Discovery probe
    user_env: str = USER_VAR
    pass_env: str = PASS_VAR
    fps: int = 10
    timeout_s: float = 1.0
    max_hosts: int = 4096                             # refuse to scan more than this many addresses
    exclude: list[str] = field(default_factory=list)  # addresses to skip
    main: bool = False                                # also add main_url (full-resolution clips)


@dataclass
class Found:
    ip: str
    vendor: str           # axis | hikvision | tapo | onvif
    name: str
    path: str             # RTSP path + query, without credentials
    codec: str = "h264"
    model: str = ""
    main_path: str = ""   # full-resolution stream, if found

    def url(self, port: int = 554, path: str | None = None) -> str:
        return f"rtsp://${{{USER_VAR}}}:${{{PASS_VAR}}}@{self.ip}:{port}{path or self.path}"


# -- candidates ---------------------------------------------------------------------------------
def scan(cidrs: list[str], port: int = 554, timeout: float = 1.0, max_hosts: int = 4096) -> list[str]:
    hosts: list[str] = []
    for c in cidrs:
        net = ipaddress.ip_network(c, strict=False)
        hosts += [str(h) for h in (net.hosts() if net.num_addresses > 2 else net)]
    if len(hosts) > max_hosts:
        raise ValueError(f"{len(hosts)} addresses to scan; narrow the ranges or raise max_hosts")

    def probe(h: str) -> str | None:
        try:
            socket.create_connection((h, port), timeout).close()
            return h
        except OSError:
            return None

    with cf.ThreadPoolExecutor(128) as ex:
        return sorted((h for h in ex.map(probe, hosts) if h), key=ipaddress.ip_address)


def ws_discovery(timeout: float = 2.0) -> list[str]:
    """IPs of ONVIF devices that answer a WS-Discovery probe on this segment."""
    msg = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" '
        'xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" '
        'xmlns:dn="http://www.onvif.org/ver10/network/wsdl">'
        f'<e:Header><w:MessageID>uuid:{uuid.uuid4()}</w:MessageID>'
        '<w:To>urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>'
        '<w:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action></e:Header>'
        '<e:Body><d:Probe><d:Types>dn:NetworkVideoTransmitter</d:Types></d:Probe></e:Body></e:Envelope>'
    ).encode()
    ips: set[str] = set()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        s.settimeout(timeout)
        s.sendto(msg, ("239.255.255.250", 3702))
        while True:
            data, (ip, _) = s.recvfrom(65535)
            if b"ProbeMatch" in data:
                ips.add(ip)
    except OSError:
        pass
    finally:
        s.close()
    return sorted(ips, key=ipaddress.ip_address)


# -- auth helpers ---------------------------------------------------------------------------------
def _digest(user: str, pw: str, method: str, uri: str, chal: str) -> str:
    p = dict(re.findall(r'(\w+)="?([^",]*)"?', chal))
    realm, nonce, qop = p.get("realm", ""), p.get("nonce", ""), p.get("qop", "")
    ha1 = hashlib.md5(f"{user}:{realm}:{pw}".encode()).hexdigest()
    ha2 = hashlib.md5(f"{method}:{uri}".encode()).hexdigest()
    if "auth" in qop.split(","):
        nc, cn = "00000001", uuid.uuid4().hex[:16]
        resp = hashlib.md5(f"{ha1}:{nonce}:{nc}:{cn}:auth:{ha2}".encode()).hexdigest()
        return (f'Digest username="{user}", realm="{realm}", nonce="{nonce}", uri="{uri}", '
                f'response="{resp}", qop=auth, nc={nc}, cnonce="{cn}"'
                + (f', opaque="{p["opaque"]}"' if "opaque" in p else ""))
    resp = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest()
    return (f'Digest username="{user}", realm="{realm}", nonce="{nonce}", uri="{uri}", response="{resp}"'
            + (f', opaque="{p["opaque"]}"' if "opaque" in p else ""))


def rtsp_describe(ip: str, path: str, user: str, pw: str, port: int = 554, timeout: float = 4.0) -> tuple[int, str]:
    """(status, SDP) of an RTSP DESCRIBE, with Basic or Digest auth when challenged. Both requests go over
    one TCP connection: Hikvision and Dahua cameras tie the Digest nonce to the connection that got the
    challenge, so an answer sent on a new connection is refused (401) even with the right password."""
    uri = f"rtsp://{ip}:{port}{path}"
    try:
        with socket.create_connection((ip, port), timeout) as s:
            s.settimeout(timeout)
            auth = None
            for cseq in (1, 2):
                req = f"DESCRIBE {uri} RTSP/1.0\r\nCSeq: {cseq}\r\nAccept: application/sdp\r\nUser-Agent: cvkit-discover\r\n"
                if auth:
                    req += f"Authorization: {auth}\r\n"
                s.sendall((req + "\r\n").encode())
                status, text, body = _rtsp_response(s)
                if status != 401 or auth is not None:
                    return status, body.decode(errors="replace")
                chals = re.findall(r"(?im)^www-authenticate:\s*(.+?)\s*$", text)
                dig = next((c for c in chals if c.lower().startswith("digest")), None)
                if dig:
                    auth = _digest(user, pw, "DESCRIBE", uri, dig)
                elif chals:
                    auth = "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()
                else:
                    return 401, ""
    except OSError:
        return 0, ""
    return 401, ""


def _rtsp_response(s: socket.socket) -> tuple[int, str, bytes]:
    """Read one RTSP response (head, then Content-Length bytes of body) from a connected socket."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = s.recv(4096)
        if not chunk:
            break
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    text = head.decode(errors="replace")
    m = re.match(r"RTSP/1\.\d (\d+)", text)
    clen = re.search(r"(?im)^content-length:\s*(\d+)", text)
    need = int(clen.group(1)) if clen else 0
    while len(body) < need:
        chunk = s.recv(4096)
        if not chunk:
            break
        body += chunk
    return (int(m.group(1)) if m else 0), text, body[:need] if need else body


def sdp_codec(sdp: str) -> str | None:
    m = re.search(r"(?im)^a=rtpmap:\d+\s+(H264|H265|HEVC)/", sdp)
    if not m:
        return None
    return "h264" if m.group(1).upper() == "H264" else "h265"


def stream_codec(url: str, timeout: float = 4.0) -> str | None:
    """"h264" or "h265": what a camera URL (RTSP DESCRIBE, its SDP) or a test file (its sample entry)
    carries; None if that cannot be told (camera unreachable, unknown container)."""
    if url.startswith("rtsp://"):
        u = urllib.parse.urlsplit(url)
        if not u.hostname:
            return None
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        st, sdp = rtsp_describe(u.hostname, path, urllib.parse.unquote(u.username or ""),
                                urllib.parse.unquote(u.password or ""), port=u.port or 554, timeout=timeout)
        return sdp_codec(sdp) if st == 200 else None
    if "://" in url:
        return None
    try:
        with open(url, "rb") as f:
            head = f.read(4 << 20)
            f.seek(0, os.SEEK_END)
            if f.tell() > len(head):    # an MP4 not written faststart keeps its moov at the end
                f.seek(-min(4 << 20, f.tell() - len(head)), os.SEEK_END)
                head += f.read()
    except OSError:
        return None
    # MP4/MOV sample entries, Matroska codec ids
    if re.search(rb"hvc1|hev1|V_MPEGH/ISO/HEVC", head):
        return "h265"
    if re.search(rb"avc1|avc3|V_MPEG4/ISO/AVC", head):
        return "h264"
    return None


def http_get(ip: str, path: str, user: str, pw: str, timeout: float = 3.0) -> tuple[int, str]:
    url = f"http://{ip}{path}"
    mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    mgr.add_password(None, f"http://{ip}/", user, pw)
    op = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(mgr),
                                     urllib.request.HTTPBasicAuthHandler(mgr))
    try:
        with op.open(url, timeout=timeout) as r:
            return r.status, r.read(65536).decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except (OSError, ValueError):
        return 0, ""


# -- per vendor -------------------------------------------------------------------------------------
AXIS_SUB = "/axis-media/media.amp?videocodec=h264&resolution={res}&fps={fps}&videokeyframeinterval={fps}"
AXIS_PREFER = ("1280x720", "1024x768", "1024x576", "800x600", "640x480", "640x360")


def _name(vendor: str, ip: str) -> str:
    o = ip.split(".")
    return f"{vendor}-{o[-2]}-{o[-1]}" if len(o) == 4 else f"{vendor}-{ip.replace(':', '-')}"


def axis_sources(ip: str, user: str, pw: str, timeout: float = 3.0) -> int:
    """How many image sensors an Axis camera has (multi-sensor P37xx/P47xx models have 2-4).

    ``ImageSource.I<n>`` lists one entry per sensor. ``Image.I<n>`` is no use for this: it also holds
    view areas and the group (quad) view. Anything unexpected counts as one sensor."""
    st, body = http_get(ip, "/axis-cgi/param.cgi?action=list&group=ImageSource", user, pw, timeout)
    n = len(set(re.findall(r"ImageSource\.I(\d+)\.", body))) if st == 200 else 0
    return max(1, min(n, 8))


def identify(ip: str, user: str, pw: str, fps: int = 10, timeout: float = 3.0) -> list[Found]:
    """Work out the maker and confirmed sub-streams for one address: one per sensor, or none."""
    # Axis: VAPIX lists the resolutions; pick a modest one and ask for a 1 s keyframe interval.
    st, body = http_get(ip, "/axis-cgi/param.cgi?action=list&group=Properties.Image.Resolution,Brand.ProdNbr",
                        user, pw, timeout)
    if st == 200 and "Properties.Image.Resolution" in body:
        res = re.search(r"Properties\.Image\.Resolution=(.*)", body).group(1).split(",")
        model = (re.search(r"Brand\.ProdNbr=(.*)", body) or [None, ""])[1].strip()
        for r in [r for r in AXIS_PREFER if r in res] or res[-1:]:
            path = AXIS_SUB.format(res=r.strip(), fps=fps)
            s, sdp = rtsp_describe(ip, path, user, pw, timeout=timeout)
            if s == 200 and sdp_codec(sdp):
                main = "/axis-media/media.amp?videocodec=h264"
                found = [Found(ip, "axis", _name("axis", ip), path, sdp_codec(sdp), model, main_path=main)]
                # Sensor 1 is the camera's default view and keeps the plain name (and its history);
                # the other sensors of a multi-sensor camera are "<name>-2", "-3", ...
                for cam in range(2, axis_sources(ip, user, pw, timeout) + 1):
                    p = f"{path}&camera={cam}"
                    s, sdp = rtsp_describe(ip, p, user, pw, timeout=timeout)
                    if s == 200 and sdp_codec(sdp):
                        found.append(Found(ip, "axis", f"{_name('axis', ip)}-{cam}", p, sdp_codec(sdp), model,
                                           main_path=f"{main}&camera={cam}"))
                return found
    # Hikvision: ISAPI device info; channel 102 is the sub-stream, 101 the main stream.
    st, body = http_get(ip, "/ISAPI/System/deviceInfo", user, pw, timeout)
    if st == 200 and "<DeviceInfo" in body:
        model = (re.search(r"<model>(.*?)</model>", body) or [None, ""])[1]
        s, sdp = rtsp_describe(ip, "/Streaming/Channels/102", user, pw, timeout=timeout)
        if s == 200 and sdp_codec(sdp):
            return [Found(ip, "hik", _name("hik", ip), "/Streaming/Channels/102", sdp_codec(sdp), model,
                          main_path="/Streaming/Channels/101")]
    # Tapo and other ONVIF cameras: try the usual sub-stream paths.
    for vendor, sub, main in (("tapo", "/stream2", "/stream1"), ("cam", "/live/ch1", "/live/ch0"),
                              ("cam", "/h264Preview_01_sub", "/h264Preview_01_main")):
        s, sdp = rtsp_describe(ip, sub, user, pw, timeout=timeout)
        if s == 200 and sdp_codec(sdp):
            return [Found(ip, vendor, _name(vendor, ip), sub, sdp_codec(sdp), main_path=main)]
    return []


def discover(cfg: DiscoverConfig, user: str | None = None, pw: str | None = None) -> list[Found]:
    user = os.environ.get(cfg.user_env, "") if user is None else user
    pw = os.environ.get(cfg.pass_env, "") if pw is None else pw
    if not user or not pw:
        raise ValueError(f"camera credentials missing: set {cfg.user_env} and {cfg.pass_env}")
    cands: set[str] = set()
    if cfg.onvif:
        cands |= set(ws_discovery())
    if cfg.cidrs:
        cands |= set(scan(cfg.cidrs, timeout=cfg.timeout_s, max_hosts=cfg.max_hosts))
    cands -= set(cfg.exclude)
    log.info("discover: %d addresses answer; identifying", len(cands))
    with cf.ThreadPoolExecutor(16) as ex:
        found = [f for fs in ex.map(lambda ip: identify(ip, user, pw, cfg.fps), sorted(cands, key=ipaddress.ip_address))
                 for f in fs]
    for f in found:
        log.info("discover: %s %s %s %s", f.name, f.vendor, f.model or "-", f.codec)
    missed = sorted(cands - {f.ip for f in found}, key=ipaddress.ip_address)
    if missed:
        log.warning("discover: no confirmed stream (wrong credentials, or not a camera): %s", ", ".join(missed))
    return found


def to_toml(found: list[Found], fps: int = 10, main: bool = True) -> str:
    out = []
    for f in found:
        out.append("[[camera]]")
        out.append(f'name = "{f.name}"')
        out.append(f'url = "{f.url()}"')
        if main and f.main_path:
            out.append(f'main_url = "{f.url(path=f.main_path)}"')
        out.append(f'codec = "{f.codec}"')
        out.append(f"fps = {fps}")
        if f.model:
            out.append(f"# {f.vendor} {f.model}")
        out.append("")
    return "\n".join(out)


def main(user: str | None = None, pw: str | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m cvkit_detect.discover", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cidr", action="append", default=[], help="range to scan, e.g. 192.168.1.0/24 (repeatable)")
    ap.add_argument("--no-onvif", action="store_true", help="skip the WS-Discovery multicast probe")
    ap.add_argument("--fps", type=int, default=10)
    ap.add_argument("--no-main", action="store_true", help="don't add main_url (full-resolution clips)")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    found = discover(DiscoverConfig(cidrs=a.cidr, onvif=not a.no_onvif, fps=a.fps), user=user, pw=pw)
    print(to_toml(found, a.fps, main=not a.no_main))
    print(f"# {len(found)} cameras", file=sys.stderr)


if __name__ == "__main__":
    main()
