#!/usr/bin/env python3
"""Release smoke test: run cvkit-detect on the looped sample video and wait for a detection event on NATS.

Three ways to run it:

  bundle   <bundle>/python/bin/python3 -I release/smoke.py --bundle <bundle dir>        (macOS)
           <bundle>\\python\\python.exe -I release\\smoke.py --bundle <bundle dir>        (Windows)
           Starts the service as the launcher would (CVKIT_HOME=<bundle>), with its own config and data
           folders in a temp dir and the bundled nats-server on a free port.
  command  python3 release/smoke.py --cmd "cvkit-detect" --model /usr/share/... ...
           Same, for an installed package (the .deb): runs the given command with a generated config.
  connect  python3 release/smoke.py --connect nats://127.0.0.1:14222
           Only waits for an event on a NATS server something else feeds (the Docker image's demo mode).

Passes when an events.detect.> message arrives (and, unless --connect, the process stops cleanly and its
nats-server with it). Prints the event and the service log tail either way. Needs nats-py (the bundle
has it).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def answers(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), 0.5).close()
        return True
    except OSError:
        return False


async def _quiet(_ex) -> None:
    pass


STATUS: list[dict] = []   # edge.status heartbeats seen while waiting


async def wait_event(url: str, timeout: float, proc: subprocess.Popen | None) -> dict | None:
    import nats
    deadline = time.monotonic() + timeout
    nc = None
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            print(f"service exited early with code {proc.returncode}")
            return None
        try:
            nc = await nats.connect(url, connect_timeout=2, max_reconnect_attempts=0, allow_reconnect=False,
                                    error_cb=_quiet)   # not up yet: retried below, so no traceback
            break
        except Exception:
            await asyncio.sleep(1)
    if nc is None:
        print(f"could not connect to {url}")
        return None
    got: asyncio.Future = asyncio.get_running_loop().create_future()
    status = STATUS

    async def on_event(msg):
        if not got.done():
            got.set_result(json.loads(msg.data))

    async def on_status(msg):
        try:
            status.append(json.loads(msg.data))
        except ValueError:
            pass

    await nc.subscribe("events.detect.>", cb=on_event)
    await nc.subscribe("edge.status.>", cb=on_status)
    # Events are stored in JetStream too: one may already be there if the service started first.
    try:
        js = nc.jetstream()
        m = await js.get_last_msg("EDGE_DETECT", "events.detect.>")
        if m and not got.done():
            got.set_result(json.loads(m.data))
    except Exception:
        pass
    try:
        while time.monotonic() < deadline:
            if proc is not None and proc.poll() is not None:
                print(f"service exited early with code {proc.returncode}")
                return None
            try:
                return await asyncio.wait_for(asyncio.shield(got), 2)
            except asyncio.TimeoutError:
                continue
        print("no detection event before the timeout; last status:", json.dumps(status[-1])[:400] if status else "none")
        return None
    finally:
        await nc.close()


def pipeline_ran(min_tier1: int = 3) -> bool:
    """Emulated runs: every camera reached "playing" and Tier 1 (decode + detector) processed frames."""
    cams = [c for st in STATUS for c in st.get("cameras", {}).values()]
    ok = bool(cams) and all(c.get("state") == "playing" or c.get("restarts", 0) > 0 for c in cams[-1:]) \
        and max(c.get("tier1_frames", 0) for c in cams) >= min_tier1
    if cams:
        last = cams[-1]
        print(f"pipeline: state {last.get('state')}, fps {last.get('fps')}, tier1_frames "
              f"{max(c.get('tier1_frames', 0) for c in cams)}, tier1_fps {last.get('tier1_fps')}")
    return ok


def stop(proc: subprocess.Popen, timeout: float = 30) -> int:
    if proc.poll() is None:
        if sys.platform == "win32":
            proc.send_signal(signal.CTRL_BREAK_EVENT)   # the child is in its own process group
        else:
            proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            print("service did not stop in time: killing it")
            proc.kill()
            proc.wait()
            return -1
    return proc.returncode


def write_config(path: Path, port: int, model: str, clip: str, data: Path, embedded: str, backend: str) -> None:
    q = lambda s: json.dumps(str(s))   # a TOML basic string is JSON-compatible for these values
    model_block = (f'backend = "onnx"\nonnx_model = {q(model)}\nonnx_format = "yolox"\nonnx_providers = ["auto"]\nslots = 1\n'
                   if backend == "onnx" else "")
    path.write_text(f"""site = "smoke"
status_interval_s = 10

[nats]
url = "nats://127.0.0.1:{port}"
embedded = {q(embedded)}
embedded_dir = {q(data / "nats")}

[model]
{model_block}
[gate]
mode = "off"            # every frame goes to the detector: the test doesn't depend on gate tuning

[clips]
dir = {q(data / "clips")}

[events]
labels = ["person", "car", "truck", "bus", "motorcycle", "bicycle", "dog", "cat"]
min_confidence = 0.4
min_frames = 3

[[camera]]
name = "sample"
url = {q(clip)}
fps = 10
""", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--bundle", help="unpacked release bundle")
    g.add_argument("--cmd", help="installed command to run, e.g. cvkit-detect")
    g.add_argument("--connect", help="only wait for an event on this NATS url")
    ap.add_argument("--model", default="", help="ONNX model (default: the bundle's yolox_tiny)")
    ap.add_argument("--clip", default="", help="video file (default: the bundle's sample)")
    ap.add_argument("--backend", default="onnx", choices=["onnx", "hailo"])
    ap.add_argument("--timeout", type=float, default=240)
    ap.add_argument("--keep", action="store_true", help="keep the temp dir")
    ap.add_argument("--emulated", action="store_true",
                    help="CPU emulation (QEMU): the detector is too slow for a track to become an event, so also pass "
                         "when the heartbeat shows the camera playing and Tier 1 frames detected")
    a = ap.parse_args()

    if a.connect:
        ev = asyncio.run(wait_event(a.connect, a.timeout, None))
        print("EVENT", json.dumps(ev) if ev else "none")
        ok = bool(ev) or (a.emulated and pipeline_ran())
        print("SMOKE PASS" + ("" if ev else " (emulated: pipeline ran, no event)") if ok else "SMOKE FAIL")
        return 0 if ok else 1

    tmp = Path(tempfile.mkdtemp(prefix="cvkit-smoke-"))
    data, port = tmp / "data", free_port()
    env = dict(os.environ, CVKIT_CONFIG_DIR=str(tmp / "config"), CVKIT_DATA_DIR=str(data), PYTHONUNBUFFERED="1")
    if a.bundle:
        b = Path(a.bundle).resolve()
        env["CVKIT_HOME"] = str(b)
        py = b / "python" / ("python.exe" if sys.platform == "win32" else "bin/python3")
        model = a.model or str(b / "models" / "yolox_tiny.onnx")
        clip = a.clip or str(b / "samples" / "person-bicycle-car-detection.mp4")
        base = [str(py), "-I", "-m", "cvkit_detect"]
        embedded = "true"
    else:
        model, clip = a.model, a.clip
        base = shlex.split(a.cmd)
        embedded = "auto"
    cfg = tmp / "detect.toml"
    write_config(cfg, port, model, clip, data, embedded, a.backend)
    log = tmp / "service.log"
    print(f"smoke: {' '.join(base)} -c {cfg}  (NATS port {port}, log {log})", flush=True)
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    t0 = time.monotonic()
    with open(log, "wb") as lf:
        proc = subprocess.Popen(base + ["-c", str(cfg)], env=env, stdout=lf, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, creationflags=flags)
        try:
            ev = asyncio.run(wait_event(f"nats://127.0.0.1:{port}", a.timeout, proc))
        finally:
            code = stop(proc)
    took = time.monotonic() - t0
    time.sleep(1)
    nats_gone = not answers(port)
    text = log.read_text(errors="replace")
    print("---- service log (tail) ----")
    print("\n".join(text.splitlines()[-40:]))
    print("----")
    print("EVENT", json.dumps(ev) if ev else "none")
    print(f"run took {took:.0f} s; service exit code {code}; nats-server stopped: {nats_gone}")
    ok = (bool(ev) or (a.emulated and pipeline_ran())) and nats_gone and code == 0
    print("SMOKE PASS" + ("" if ev else " (emulated: pipeline ran, no event)") if ok else "SMOKE FAIL")
    if not a.keep and ok:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
