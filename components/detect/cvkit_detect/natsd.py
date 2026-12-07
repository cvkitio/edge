"""A local NATS JetStream server for boxes that don't run one already.

The edge Pi runs nats-server as a system service (a leaf node of the hub), and the Docker image starts
one in its entrypoint. A desktop install (macOS, Windows, a Linux tarball) has neither, so cvkit-detect
starts the nats-server binary it ships with, on the configured local address, and stops it on exit.

    [nats]
    url = "nats://127.0.0.1:4222"
    embedded = "auto"     # auto: start one only if nothing answers on url | true: always | false: never
    # embedded_bin = ""   # default: $CVKIT_NATS_SERVER, <bundle>/bin, then PATH
    # embedded_dir = ""   # JetStream store; default: <data dir>/nats

The server listens on the url's host and port only (127.0.0.1 by default), so nothing outside the
machine reaches it unless the config says otherwise.
"""

from __future__ import annotations

import logging
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse

log = logging.getLogger(__name__)

EXE = "nats-server.exe" if sys.platform == "win32" else "nats-server"


def host_port(url: str) -> tuple[str, int]:
    u = urllib.parse.urlsplit(url if "://" in url else f"nats://{url}")
    return u.hostname or "127.0.0.1", u.port or 4222


def is_local(url: str) -> bool:
    return host_port(url)[0] in ("127.0.0.1", "localhost", "::1", "0.0.0.0")


def answers(url: str, timeout: float = 0.5) -> bool:
    host, port = host_port(url)
    try:
        socket.create_connection((host, port), timeout).close()
        return True
    except OSError:
        return False


def find_binary(configured: str = "") -> str | None:
    for c in (configured, os.environ.get("CVKIT_NATS_SERVER", "")):
        if c and os.path.isfile(c):
            return c
    home = os.environ.get("CVKIT_HOME")
    if home and os.path.isfile(os.path.join(home, "bin", EXE)):
        return os.path.join(home, "bin", EXE)
    return shutil.which(EXE) or next((p for p in ("/usr/lib/cvkit-detect/nats-server", "/usr/sbin/nats-server",
                                                "/usr/local/bin/nats-server")
                                      if os.path.isfile(p)), None)


class EmbeddedNats:
    def __init__(self, url: str, store_dir: str, binary: str = "", log_file: str = ""):
        self.url, self.store_dir, self.binary, self.log_file = url, store_dir, binary, log_file
        self.proc: subprocess.Popen | None = None

    def start(self, wait_s: float = 15.0) -> None:
        exe = find_binary(self.binary)
        if not exe:
            raise RuntimeError(f"no NATS server answers on {self.url} and no {EXE} was found to start one "
                               "(set [nats] embedded_bin, or install nats-server)")
        host, port = host_port(self.url)
        os.makedirs(self.store_dir, exist_ok=True)
        args = [exe, "-js", "-sd", self.store_dir, "-a", host, "-p", str(port)]
        out = open(self.log_file, "ab") if self.log_file else subprocess.DEVNULL
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
        log.info("starting %s (JetStream store %s) on %s:%d", exe, self.store_dir, host, port)
        self.proc = subprocess.Popen(args, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                     creationflags=flags)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"nats-server exited with code {self.proc.returncode}"
                                   + (f"; see {self.log_file}" if self.log_file else ""))
            if answers(self.url, 0.25):
                return
            time.sleep(0.1)
        raise RuntimeError(f"nats-server did not start listening on {host}:{port} in {wait_s:.0f} s")

    def stop(self, timeout: float = 5.0) -> None:
        p, self.proc = self.proc, None
        if p is None or p.poll() is not None:
            return
        p.terminate()   # SIGTERM on Unix (clean shutdown), TerminateProcess on Windows
        try:
            p.wait(timeout)
        except subprocess.TimeoutExpired:
            p.kill()


def maybe_start(url: str, mode, store_dir: str, binary: str = "", log_file: str = "") -> EmbeddedNats | None:
    """Start a local server if the config asks for one; returns it (call .stop() on exit) or None."""
    mode = str(mode).lower()
    if mode in ("false", "no", "off", "0") or not is_local(url):
        return None
    if mode == "auto":
        # Give a system nats-server that is still starting (boot) a few seconds before taking its port.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if answers(url):
                return None
            time.sleep(0.25)
    srv = EmbeddedNats(url, store_dir, binary, log_file)
    srv.start()
    return srv
