"""Where a desktop install keeps its config, credentials and data, per OS.

A release bundle's launcher sets CVKIT_HOME to the bundle root (models, nats-server, the inspector
library). The user's own files live outside the bundle, so unpacking a newer release keeps them:

    macOS    ~/Library/Application Support/cvkit/{detect.toml, cameras.env, data/}
    Windows  %APPDATA%\\cvkit\\{detect.toml, cameras.env}   and   %LOCALAPPDATA%\\cvkit\\data
    Linux    ~/.config/cvkit/{detect.toml, cameras.env}      and   ~/.local/share/cvkit

CVKIT_CONFIG_DIR and CVKIT_DATA_DIR override them (the smoke tests use this). The Pi's system install
keeps /etc/cvkit and /var/lib/cvkit and doesn't use this module.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path


def bundle_root() -> Path | None:
    h = os.environ.get("CVKIT_HOME")
    return Path(h) if h else None


def config_dir() -> Path:
    if os.environ.get("CVKIT_CONFIG_DIR"):
        return Path(os.environ["CVKIT_CONFIG_DIR"])
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "cvkit"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "cvkit"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "cvkit"


def data_dir() -> Path:
    if os.environ.get("CVKIT_DATA_DIR"):
        return Path(os.environ["CVKIT_DATA_DIR"])
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "cvkit" / "data"
    if sys.platform == "darwin":
        return config_dir() / "data"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "cvkit"


def model_path(name: str) -> Path:
    """A model shipped in the bundle (models/<name>.onnx), else next to the Docker image's copy."""
    root = bundle_root()
    for d in ([root / "models"] if root else []) + [Path("/opt/cvkit/models")]:
        if (d / f"{name}.onnx").exists():
            return d / f"{name}.onnx"
    return (root / "models" if root else Path("/opt/cvkit/models")) / f"{name}.onnx"


def sample_clip() -> Path | None:
    root = bundle_root()
    for p in ([root / "samples" / "person-bicycle-car-detection.mp4"] if root else []) + \
             [Path("/var/lib/cvkit/samples/person-bicycle-car-detection.mp4"),
              Path("/opt/cvkit/samples/person-bicycle-car-detection.mp4"),
              Path("/usr/share/cvkit-detect/samples/person-bicycle-car-detection.mp4")]:
        if p.exists():
            return p
    return None


def load_env_file(path: str | os.PathLike) -> list[str]:
    """KEY=VALUE lines (# comments, optional quotes) into os.environ, never overriding what is already set.

    Returns the names it set. This is how the camera username and password reach ${CAMERA_USER} and
    ${CAMERA_PASS} in the config without being written into it.
    """
    out = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip().removeprefix("export ").strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        if k and k not in os.environ:
            os.environ[k] = v
            out.append(k)
    return out


def write_private(path: str | os.PathLike, text: str) -> None:
    """Write a file only this user can read (0600 on Unix; on Windows %APPDATA% is already per-user)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, p)
    if sys.platform != "win32":
        os.chmod(p, stat.S_IRUSR | stat.S_IWUSR)
