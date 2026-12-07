#!/usr/bin/env python3
"""Assemble a self-contained cvkit-detect bundle for macOS (Apple silicon) or Windows x64.

    python3 release/bundle.py --target windows-x64 --out dist/    (on Linux: cross-assembled, wheels only)
    python3 release/bundle.py --target macos-arm64 --out dist/    (on the Mac: needs cc for the inspector)

Layout of the bundle (cvkit-detect-<version>-<target>/):

    cvkit | cvkit.cmd        launcher: first run sets up cameras, then runs (see cvkit_detect/cli.py)
    python/                  CPython 3.12 (python-build-standalone) with every Python package installed
    bin/nats-server[.exe]    NATS JetStream server, started on 127.0.0.1:4222 unless one already runs
    lib/<inspector>          the Tier 0 motion gate (emd_inspector.c) as a .dylib / .dll
    models/                  YOLOX nano, tiny and s (ONNX)
    samples/                 the demo video
    LICENSE, THIRD_PARTY_NOTICES.md, licenses/, README.txt, VERSION

Every download is pinned in release/pins.env (SHA-256) or release/requirements/<target>.txt (pip
hashes) and lands in its own cache directory (~/.cache/cvkit-release, or $CVKIT_RELEASE_CACHE); nothing
downloaded is executed during the build except the bundle's own CPython (macOS only).
Output: <out>/cvkit-detect-<version>-<target>.tar.gz (macOS) or .zip (Windows).
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DETECT = REPO / "components" / "detect"
EMD = REPO / "components" / "emd"
TARGETS = {
    "macos-arm64": {"pbs": "aarch64-apple-darwin", "nats": "darwin-arm64", "nats_ext": "tar.gz",
                    "pip_platform": None, "lib": "libemd_inspector.dylib", "archive": "tar.gz"},
    "windows-x64": {"pbs": "x86_64-pc-windows-msvc", "nats": "windows-amd64", "nats_ext": "zip",
                    "pip_platform": "win_amd64", "lib": "emd_inspector.dll", "archive": "zip"},
}


def pins() -> dict[str, str]:
    out = {}
    for line in (REPO / "release" / "pins.env").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    return out


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch(url: str, want: str, name: str) -> Path:
    """Download into its own cache directory (keyed by checksum) and verify; reuse a verified copy."""
    if not want:
        raise SystemExit(f"no checksum pinned for {url}")
    cache = Path(os.environ.get("CVKIT_RELEASE_CACHE", Path.home() / ".cache" / "cvkit-release")) / want[:16]
    cache.mkdir(parents=True, exist_ok=True)
    dest = cache / name
    if dest.exists() and sha256(dest) == want:
        return dest
    part = dest.with_name(name + ".part")
    print(f"  fetch {url}", flush=True)
    req = urllib.request.Request(url, headers={"User-Agent": "cvkit-release-build"})
    with urllib.request.urlopen(req, timeout=300) as r, open(part, "wb") as f:
        shutil.copyfileobj(r, f)
    got = sha256(part)
    if got != want:
        part.unlink()
        raise SystemExit(f"checksum mismatch for {url}: got {got}, pinned {want}")
    part.rename(dest)
    return dest


def safe_extract_tar(archive: Path, dest: Path, strip: int = 0) -> None:
    with tarfile.open(archive) as t:
        members = []
        for m in t.getmembers():
            parts = Path(m.name).parts[strip:]
            if not parts:
                continue
            if m.name.startswith("/") or ".." in Path(m.name).parts or m.isdev():
                raise SystemExit(f"unsafe path in {archive}: {m.name}")
            if m.issym() or m.islnk():
                if os.path.isabs(m.linkname) or ".." in Path(m.linkname).parts:
                    raise SystemExit(f"unsafe link in {archive}: {m.name} -> {m.linkname}")
                if m.islnk():
                    m.linkname = str(Path(*Path(m.linkname).parts[strip:]))
            m.name = str(Path(*parts))
            members.append(m)
        # Members are checked above; Python >= 3.12 (and backports) also take a filter.
        kw = {"filter": "tar"} if hasattr(tarfile, "data_filter") else {}
        t.extractall(dest, members=members, **kw)


def safe_extract_zip(archive: Path, dest: Path) -> None:
    with zipfile.ZipFile(archive) as z:
        for n in z.namelist():
            if n.startswith("/") or ".." in Path(n).parts:
                raise SystemExit(f"unsafe path in {archive}: {n}")
            target = dest / n
            if n.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(n) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)


def build_inspector(target: str, out: Path) -> None:
    src = EMD / "src" / "emd_inspector.c"
    inc = EMD / "include"
    if target == "macos-arm64":
        cmd = [os.environ.get("CC", "cc"), "-O2", "-dynamiclib", "-arch", "arm64", "-mmacosx-version-min=12.0",
               "-I", str(inc), str(src), "-o", str(out)]
    else:   # cross-compile with mingw-w64; without dllexport, GNU ld exports every global function
        cc = os.environ.get("MINGW_CC", "x86_64-w64-mingw32-gcc")
        cmd = [cc, "-O2", "-shared", "-static-libgcc", "-I", str(inc), str(src), "-o", str(out)]
    print("  " + " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)


def install_python_packages(target: str, cfg: dict, root: Path) -> Path:
    req = REPO / "release" / "requirements" / f"{target}.txt"
    common = ["--require-hashes", "--only-binary=:all:", "--no-deps", "--no-compile", "--disable-pip-version-check",
              "-r", str(req)]
    if cfg["pip_platform"]:   # cross: install wheels for the target into its site-packages
        site = root / "python" / "Lib" / "site-packages"
        tmp = root / "_pip_target"
        subprocess.run([sys.executable, "-m", "pip", "install", "--target", str(tmp), "--platform", cfg["pip_platform"],
                        "--python-version", "3.12", "--implementation", "cp", "--abi", "cp312", "--abi", "abi3",
                        "--abi", "none", *common], check=True)
        shutil.rmtree(tmp / "bin", ignore_errors=True)   # Linux console scripts: useless on Windows
        for p in tmp.iterdir():
            shutil.move(str(p), site / p.name)
        tmp.rmdir()
    else:
        py = root / "python" / "bin" / "python3"
        subprocess.run([str(py), "-m", "pip", "install", *common], check=True)
        site = next((root / "python" / "lib").glob("python3.*/site-packages"))
    # cvkit-detect itself: pure Python
    shutil.copytree(DETECT / "cvkit_detect", site / "cvkit_detect",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    return site


# GStreamer plugins the pipeline uses (pipeline.py, clips.py, thumbs.py). The wheels ship about 230; scanning
# them all makes the first Gst.init take minutes, and unused plugins are dead weight. Hardware decoders:
# VideoToolbox on macOS (applemedia: vtdec); on Windows, software decode until d3d11/nvcodec/qsv can be
# tested on a PC with a GPU.
KEEP_PLUGINS = {"coreelements", "app", "playback", "typefindfunctions", "videoconvertscale", "videorate", "pbtypes",
                "rtsp", "rtp", "rtpmanager", "udp", "tcp", "isomp4", "matroska", "jpeg", "videoparsersbad",
                "codectimestamper", "libav", "openh264"}
KEEP_PLUGINS_OS = {"macos-arm64": {"applemedia"}, "windows-x64": set()}


def prune_plugins(target: str, site: Path) -> None:
    keep = KEEP_PLUGINS | KEEP_PLUGINS_OS[target]
    kept, removed = [], 0
    for d in site.glob("gstreamer_*/lib/gstreamer-1.0"):
        for f in d.iterdir():
            if f.suffix not in (".dll", ".dylib", ".so"):
                continue
            name = f.stem.removeprefix("lib").removeprefix("gst")
            if name in keep:
                kept.append(name)
            else:
                f.unlink()
                removed += 1
    missing = keep - set(kept) - {"tcp", "codectimestamper", "openh264", "pbtypes"}
    if missing:
        raise SystemExit(f"GStreamer plugins missing from the wheels: {sorted(missing)}")
    print(f"  GStreamer plugins: kept {len(kept)} ({', '.join(sorted(kept))}), removed {removed}", flush=True)


def collect_licences(root: Path, site: Path, nats_dir: Path, p: dict) -> None:
    lic = root / "licenses"
    lic.mkdir()
    for di in sorted(site.glob("*.dist-info")):
        files = [f for f in di.rglob("*") if f.is_file() and any(k in f.name.upper() for k in ("LICEN", "COPYING", "NOTICE"))]
        for f in files:
            dest = lic / di.name.split("-")[0] / f.relative_to(di)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dest)
    for f in (site / "cv2").glob("LICENSE*"):
        shutil.copy2(f, lic / f"opencv-{f.name}")
    for cand in [root / "python" / "LICENSE.txt", *(root / "python").glob("lib/python3.*/LICENSE.txt"),
                 root / "python" / "Lib" / "LICENSE.txt"]:
        if cand.exists():
            shutil.copy2(cand, lic / "cpython-LICENSE.txt")
            break
    for f in nats_dir.glob("LICENSE*"):
        shutil.copy2(f, lic / "nats-server-LICENSE")
    y = fetch(f"https://raw.githubusercontent.com/Megvii-BaseDetection/YOLOX/{p['YOLOX_COMMIT']}/LICENSE",
              p["YOLOX_LICENSE_SHA256"], "YOLOX-LICENSE")
    shutil.copy2(y, lic / "YOLOX-LICENSE")
    (lic / "sample-video-CC-BY-4.0.txt").write_text(
        "person-bicycle-car-detection.mp4 from https://github.com/intel-iot-devkit/sample-videos "
        f"(commit {p['SAMPLE_COMMIT']}), by Intel IoT DevKit, licensed CC-BY 4.0: "
        "https://creativecommons.org/licenses/by/4.0/ . Used unmodified.\n")


LAUNCHER_SH = """#!/bin/sh
# cvkit launcher (macOS / Linux bundle). ./cvkit [setup|run|demo|discover|paths]
HERE="$(cd "$(dirname "$0")" && pwd)"
export CVKIT_HOME="$HERE"
exec "$HERE/python/bin/python3" -I -m cvkit_detect.cli "$@"
"""

LAUNCHER_CMD = r"""@echo off
rem cvkit launcher (Windows bundle). cvkit [setup^|run^|demo^|discover^|paths]
setlocal
set "CVKIT_HOME=%~dp0"
if not exist "%SystemRoot%\System32\msvcp140.dll" (
  echo cvkit needs the Microsoft Visual C++ 2015-2022 runtime, which this PC doesn't have yet.
  echo Installing it with winget ^(Microsoft.VCRedist.2015+.x64; Windows asks for permission^)...
  winget install --id Microsoft.VCRedist.2015+.x64 -e --silent --accept-package-agreements --accept-source-agreements
  if not exist "%SystemRoot%\System32\msvcp140.dll" (
    echo Could not install it. Download it from https://aka.ms/vs/17/release/vc_redist.x64.exe and run cvkit again.
    exit /b 1
  )
)
"%~dp0python\python.exe" -I -m cvkit_detect.cli %*
"""

README = """cvkit-detect {version} for {target}

Start:   {start}
         The first run finds the cameras on your network, asks for their username and password (stored only
         on this computer, in the folder `cvkit paths` shows) and starts watching. Detections are printed as
         they happen, with a summary line every 30 seconds.
Try it without cameras:   {demo}
Find cameras again:       {setup}

Events are published to a NATS JetStream server on 127.0.0.1:4222 (subjects events.detect.<site>.<camera>,
events.motion.*, snapshots.*), which cvkit starts itself and stores under the data folder.

Docs: https://github.com/cvkitio/edge/blob/main/components/detect/INSTALL.md
Licences: LICENSE (cvkit-detect, MIT), THIRD_PARTY_NOTICES.md and licenses/.
"""


def write_text(path: Path, text: str, crlf: bool = False) -> None:
    with open(path, "w", encoding="utf-8", newline="\r\n" if crlf else "\n") as f:   # Path.write_text(newline=) is 3.10+
        f.write(text)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--target", required=True, choices=sorted(TARGETS))
    ap.add_argument("--out", default=str(REPO / "dist"))
    ap.add_argument("--version", default="")
    ap.add_argument("--inspector", default="", help="prebuilt inspector library (skip compiling)")
    a = ap.parse_args()
    cfg, p = TARGETS[a.target], pins()
    key = a.target.replace("-", "_")
    version = a.version or subprocess.run(["git", "-C", str(REPO), "describe", "--always", "--dirty"],
                                          capture_output=True, text=True).stdout.strip()
    name = f"cvkit-detect-{version}-{a.target}"
    out = Path(a.out).resolve()
    root = out / name
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    print(f"bundle {name}", flush=True)

    pbs = fetch(f"https://github.com/astral-sh/python-build-standalone/releases/download/{p['PBS_RELEASE']}/"
                f"cpython-{p['PBS_PYTHON']}+{p['PBS_RELEASE']}-{cfg['pbs']}-install_only_stripped.tar.gz",
                p[f"PBS_SHA256_{key}"], f"cpython-{cfg['pbs']}.tar.gz")
    safe_extract_tar(pbs, root)   # -> root/python
    site = install_python_packages(a.target, cfg, root)
    prune_plugins(a.target, site)

    nv = p["NATS_VERSION"]
    nats = fetch(f"https://github.com/nats-io/nats-server/releases/download/v{nv}/nats-server-v{nv}-{cfg['nats']}.{cfg['nats_ext']}",
                 p[f"NATS_SHA256_{key}"], f"nats-server-{cfg['nats']}.{cfg['nats_ext']}")
    ndir = root / "_nats"
    ndir.mkdir()
    if cfg["nats_ext"] == "zip":
        safe_extract_zip(nats, ndir)
    else:
        safe_extract_tar(nats, ndir)
    (root / "bin").mkdir()
    exe = "nats-server.exe" if a.target.startswith("windows") else "nats-server"
    found = next(ndir.rglob(exe))
    shutil.copy2(found, root / "bin" / exe)
    (root / "bin" / exe).chmod(0o755)
    ndir = found.parent
    (root / "lib").mkdir()
    if a.inspector:
        shutil.copy2(a.inspector, root / "lib" / cfg["lib"])
    else:
        build_inspector(a.target, root / "lib" / cfg["lib"])
    collect_licences(root, site, ndir, p)
    shutil.rmtree(root / "_nats")

    (root / "models").mkdir()
    for m in ("yolox_nano", "yolox_tiny", "yolox_s"):
        f = fetch(f"https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/{m}.onnx",
                  p[f"YOLOX_SHA256_{m}"], f"{m}.onnx")
        shutil.copy2(f, root / "models" / f"{m}.onnx")
    (root / "samples").mkdir()
    clip = fetch(f"https://raw.githubusercontent.com/intel-iot-devkit/sample-videos/{p['SAMPLE_COMMIT']}/"
                 "person-bicycle-car-detection.mp4", p["SAMPLE_SHA256"], "person-bicycle-car-detection.mp4")
    shutil.copy2(clip, root / "samples" / clip.name)

    shutil.copy2(REPO / "LICENSE", root / "LICENSE")
    shutil.copy2(DETECT / "THIRD_PARTY_NOTICES.md", root / "THIRD_PARTY_NOTICES.md")
    (root / "VERSION").write_text(version + "\n")
    win = a.target.startswith("windows")
    write_text(root / "README.txt", README.format(
        version=version, target=a.target, start="double-click cvkit.cmd, or run  .\\cvkit.cmd" if win else "./cvkit",
        demo=".\\cvkit.cmd demo" if win else "./cvkit demo", setup=".\\cvkit.cmd setup" if win else "./cvkit setup"),
        crlf=win)
    if win:
        write_text(root / "cvkit.cmd", LAUNCHER_CMD, crlf=True)
    else:
        write_text(root / "cvkit", LAUNCHER_SH)
        (root / "cvkit").chmod(0o755)

    out.mkdir(parents=True, exist_ok=True)
    if cfg["archive"] == "zip":
        art = out / f"{name}.zip"
        with zipfile.ZipFile(art, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for f in sorted(root.rglob("*")):
                z.write(f, Path(name) / f.relative_to(root))
    else:
        art = out / f"{name}.tar.gz"
        with tarfile.open(art, "w:gz", compresslevel=6) as t:
            t.add(root, arcname=name)
    print(f"{art}  {art.stat().st_size / 1e6:.0f} MB  sha256 {sha256(art)}", flush=True)


if __name__ == "__main__":
    main()
