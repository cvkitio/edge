"""cvkit: the launcher of a cvkit-detect release bundle (macOS, Windows, Linux).

    cvkit              first run: set up (find cameras, ask for their login), then start; later: start
    cvkit setup        find the cameras again and rewrite the config (asks before replacing it)
    cvkit run          start with the saved config
    cvkit demo         start on the bundled sample video, no cameras needed
    cvkit discover     list the cameras on a network (prints [[camera]] blocks)
    cvkit paths        where the config, credentials and data are

The config is detect.toml in the per-user config folder (`cvkit paths`). The camera username and password
are kept beside it in cameras.env, readable only by you, and the config refers to them as ${CAMERA_USER}
and ${CAMERA_PASS}. Events go to a NATS JetStream server that cvkit starts on 127.0.0.1:4222 unless one
is already running there.
"""

from __future__ import annotations

import argparse
import getpass
import ipaddress
import logging
import os
import socket
import sys
from pathlib import Path

from . import home

log = logging.getLogger("cvkit")

SAMPLE_NOTE = "Intel IoT DevKit sample video (CC-BY 4.0), looped"


def default_model() -> tuple[str, str]:
    """(model name, why): YOLOX-s where an accelerator makes it cheap, YOLOX-tiny on a plain CPU."""
    if sys.platform == "darwin":
        return "yolox_s", "CoreML on Apple silicon"
    return "yolox_tiny", "CPU (DirectML is tried first on Windows)" if sys.platform == "win32" else "CPU"


def local_cidrs() -> list[str]:
    """The /24 around this machine's main IPv4 address (no packet is sent: a UDP connect only picks a route)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))   # TEST-NET-1: never routed anywhere real
        ip = s.getsockname()[0]
        s.close()
    except OSError:
        return []
    if ip.startswith("127."):
        return []
    return [str(ipaddress.ip_network(f"{ip}/24", strict=False))]


def toml_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_config(site: str, cameras_toml: str, cidrs: list[str] | None = None, model: str | None = None,
                  data: Path | None = None) -> str:
    name, why = (model, "") if model else default_model()
    data = data or home.data_dir()
    disc = ""
    if cidrs:
        disc = ("\n# To find cameras again at every start (new cameras appear on their own), uncomment:\n"
                "# [discover]\n# cidrs = [" + ", ".join(toml_str(c) for c in cidrs) + "]\n# onvif = true\n")
    return f"""# cvkit-detect, written by `cvkit setup`. Edit freely; `cvkit setup` asks before replacing it.
# Camera credentials are in cameras.env next to this file (CAMERA_USER, CAMERA_PASS).

site = {toml_str(site)}                 # NATS subject token: events.detect.<site>.<camera>
status_interval_s = 30

[nats]
url = "nats://127.0.0.1:4222"
embedded = "auto"                # start the bundled nats-server unless one already answers on url
embedded_dir = {toml_str(str(data / "nats"))}

{model_block(name, why)}
[gate]
mode = "on"

[clips]
dir = {toml_str(str(data / "clips"))}

[events]
labels = ["person", "car", "truck", "bus", "motorcycle", "bicycle", "dog", "cat"]
min_confidence = 0.5
{disc}
{cameras_toml}"""


def model_block(name: str, why: str) -> str:
    """[model]: ONNX Runtime by default; the Hailo HAT when CVKIT_BACKEND=hailo (the .deb's cvkit wrapper on a Pi)."""
    if os.environ.get("CVKIT_BACKEND") == "hailo":
        return ('[model]\nbackend = "hailo"\nhef = "/usr/share/hailo-models/yolov8s_h8l.hef"   '
                '# Hailo-8: yolov8s_h8.hef\nslots = 6\n')
    return (f'[model]\nbackend = "onnx"\nonnx_model = {toml_str(str(home.model_path(name)))}   '
            f'# {why or name}; yolox_tiny / yolox_s / yolox_nano are bundled\nonnx_format = "yolox"\n'
            'onnx_providers = ["auto"]        # CoreML (Mac), DirectML (Windows), else CPU\nslots = 2\n')


def demo_camera() -> str:
    clip = home.sample_clip()
    if clip is None:
        raise SystemExit("the sample video isn't in this install (samples/person-bicycle-car-detection.mp4)")
    return f'[[camera]]\nname = "demo"\nurl = {toml_str(str(clip))}   # {SAMPLE_NOTE}\nfps = 10\n'


def ask(prompt: str, default: str = "") -> str:
    v = input(f"{prompt}{f' [{default}]' if default else ''}: ").strip()
    return v or default


def setup(a) -> Path:
    from .discover import DiscoverConfig, discover, to_toml
    cfg_dir = home.config_dir()
    cfg_path, env_path = cfg_dir / "detect.toml", cfg_dir / "cameras.env"
    interactive = sys.stdin.isatty() and not a.yes
    if cfg_path.exists() and interactive and ask(f"{cfg_path} exists. Replace it? (y/N)", "n").lower() != "y":
        return cfg_path
    print("cvkit setup: finding your cameras.\n")
    cidrs = a.cidr or local_cidrs()
    if interactive:
        cidrs = [c.strip() for c in ask("Camera network(s) to scan, comma-separated", ", ".join(cidrs)).split(",")
                 if c.strip()]
    user = a.user or os.environ.get("CAMERA_USER") or (ask("Camera username", "admin") if interactive else "")
    pw = os.environ.get("CAMERA_PASS") or (getpass.getpass("Camera password (not shown): ") if interactive else "")
    if a.password_stdin:
        pw = sys.stdin.readline().rstrip("\r\n")
    if not user or not pw:
        raise SystemExit("need the camera username and password (prompted, or CAMERA_USER / CAMERA_PASS)")
    found = []
    if cidrs or not a.no_onvif:
        print(f"Scanning {', '.join(cidrs) or 'the local segment (ONVIF)'} for RTSP cameras (about a minute)...")
        found = discover(DiscoverConfig(cidrs=cidrs, onvif=not a.no_onvif, fps=10, main=False), user, pw)
    for f in found:
        print(f"  found {f.name:<20} {f.vendor} {f.model} ({f.codec})")
    cams = to_toml(found, 10, main=False)
    if not found:
        print("\nNo cameras confirmed. Check the username and password, and that the cameras serve RTSP on port 554.")
        if interactive and ask("Save the config with the demo video instead, to try cvkit now? (Y/n)", "y").lower() == "n":
            raise SystemExit(1)
        cams = demo_camera()
    home.write_private(env_path, f"# cvkit camera login, read by cvkit-detect at start\nCAMERA_USER={user}\nCAMERA_PASS={pw}\n")
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(render_config(a.site, cams, cidrs), encoding="utf-8")
    print(f"\nWrote {cfg_path}\n  and {env_path} (readable only by you)")
    if os.environ.get("CVKIT_SERVICE"):
        print(f"Apply it with:  sudo systemctl restart {os.environ['CVKIT_SERVICE']}")
    return cfg_path


def run(cfg_path: Path, verbose: bool = False) -> None:
    from . import __main__ as detect
    print(f"cvkit-detect: config {cfg_path}\n  events: nats://127.0.0.1:4222, subject events.detect.>   (Ctrl+C stops)\n",
          flush=True)
    detect.main(["-c", str(cfg_path)] + (["-v"] if verbose else []))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="cvkit", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", default="start",
                    choices=["start", "setup", "run", "demo", "discover", "paths"])
    ap.add_argument("--cidr", action="append", default=[], help="network to scan, e.g. 192.168.1.0/24 (repeatable)")
    ap.add_argument("--user", default="", help="camera username (default: prompt, or $CAMERA_USER)")
    ap.add_argument("--password-stdin", action="store_true", help="read the camera password from stdin")
    ap.add_argument("--no-onvif", action="store_true", help="skip the ONVIF multicast probe")
    ap.add_argument("--site", default="home")
    ap.add_argument("--yes", action="store_true", help="don't ask questions (setup)")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    cfg_path = home.config_dir() / "detect.toml"
    if a.command == "paths":
        print(f"bundle   {home.bundle_root() or '-'}\nconfig   {cfg_path}\n"
              f"login    {cfg_path.with_name('cameras.env')}\ndata     {home.data_dir()}")
    elif a.command == "discover":
        from . import discover as d
        sys.argv = ["cvkit discover"] + [x for c in a.cidr for x in ("--cidr", c)] + (["--no-onvif"] if a.no_onvif else [])
        # --user / --password-stdin, else $CAMERA_USER / $CAMERA_PASS (discover() reads those when given None)
        pw = sys.stdin.readline().rstrip("\r\n") if a.password_stdin else None
        d.main(user=a.user or None, pw=pw)
    elif a.command == "demo":
        p = home.data_dir() / "demo.toml"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(render_config(a.site, demo_camera(), data=home.data_dir() / "demo"), encoding="utf-8")
        run(p, a.verbose)
    elif a.command == "setup":
        setup(a)
    else:
        if a.command == "start" and not cfg_path.exists():
            setup(a)
        if not cfg_path.exists():
            raise SystemExit(f"no config at {cfg_path}: run `cvkit setup`")
        run(cfg_path, a.verbose)


if __name__ == "__main__":
    main()
