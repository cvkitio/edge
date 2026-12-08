"""Desktop/bundle helpers: env file, per-user paths, embedded NATS decisions, the generated config."""

import os
import socket
import sys

import pytest

from cvkit_detect import cli, config, home, motion, natsd


def test_env_file_never_overrides(tmp_path, monkeypatch):
    f = tmp_path / "cameras.env"
    f.write_text("# login\nCAMERA_USER=viewer\nexport CAMERA_PASS='p@ss/w0rd=1'\n\nJUNK\n")
    monkeypatch.delenv("CAMERA_PASS", raising=False)
    monkeypatch.setenv("CAMERA_USER", "already")
    assert home.load_env_file(f) == ["CAMERA_PASS"]
    assert os.environ["CAMERA_USER"] == "already"
    assert os.environ["CAMERA_PASS"] == "p@ss/w0rd=1"


def test_write_private(tmp_path):
    p = tmp_path / "sub" / "cameras.env"
    home.write_private(p, "A=1\n")
    assert p.read_text() == "A=1\n"
    if sys.platform != "win32":
        assert (p.stat().st_mode & 0o777) == 0o600


def test_dirs_follow_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("CVKIT_CONFIG_DIR", str(tmp_path / "c"))
    monkeypatch.setenv("CVKIT_DATA_DIR", str(tmp_path / "d"))
    assert home.config_dir() == tmp_path / "c"
    assert home.data_dir() == tmp_path / "d"


def test_bundle_paths(tmp_path, monkeypatch):
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "yolox_tiny.onnx").write_bytes(b"x")
    (tmp_path / "samples").mkdir()
    (tmp_path / "samples" / "person-bicycle-car-detection.mp4").write_bytes(b"x")
    monkeypatch.setenv("CVKIT_HOME", str(tmp_path))
    assert home.model_path("yolox_tiny") == tmp_path / "models" / "yolox_tiny.onnx"
    assert home.sample_clip() == tmp_path / "samples" / "person-bicycle-car-detection.mp4"
    assert str(tmp_path / "lib" / motion.LIB_NAME) in motion._candidates()


def test_host_port_and_locality():
    assert natsd.host_port("nats://127.0.0.1:4222") == ("127.0.0.1", 4222)
    assert natsd.host_port("nats://hub.example:7422") == ("hub.example", 7422)
    assert natsd.host_port("localhost") == ("localhost", 4222)
    assert natsd.is_local("nats://localhost:4333")
    assert not natsd.is_local("nats://hub.example:4222")


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_maybe_start_decisions(tmp_path):
    url = f"nats://127.0.0.1:{_free_port()}"
    assert natsd.maybe_start(url, False, str(tmp_path)) is None          # never
    assert natsd.maybe_start("nats://hub.example:4222", "auto", str(tmp_path)) is None   # not local
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    busy = f"nats://127.0.0.1:{listener.getsockname()[1]}"
    try:
        assert natsd.maybe_start(busy, "auto", str(tmp_path)) is None    # something already answers
    finally:
        listener.close()


@pytest.mark.skipif(natsd.find_binary() is None, reason="no nats-server binary here")
def test_embedded_server_starts_and_stops(tmp_path):
    url = f"nats://127.0.0.1:{_free_port()}"
    srv = natsd.maybe_start(url, "auto", str(tmp_path / "js"))
    assert srv is not None and natsd.answers(url)
    srv.stop()
    assert not natsd.answers(url)


def test_generated_config_loads(tmp_path, monkeypatch):
    monkeypatch.setenv("CVKIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CAMERA_USER", "u")
    monkeypatch.setenv("CAMERA_PASS", "p@ss")
    cams = '[[camera]]\nname = "axis-1-20"\nurl = "rtsp://${CAMERA_USER}:${CAMERA_PASS}@192.0.2.20:554/axis-media/media.amp"\nfps = 10\n'
    p = tmp_path / "detect.toml"
    p.write_text(cli.render_config("home", cams, ["192.0.2.0/24"]))
    cfg = config.load(p)
    assert cfg.backend == "onnx" and cfg.nats_embedded == "auto"
    assert cfg.nats_embedded_dir == str(tmp_path / "data" / "nats")
    assert cfg.cameras[0].url == "rtsp://u:p%40ss@192.0.2.20:554/axis-media/media.amp"
    assert cfg.clips.dir == str(tmp_path / "data" / "clips")


def test_windows_paths_survive_toml(tmp_path):
    cams = '[[camera]]\nname = "demo"\nurl = ' + cli.toml_str(r"C:\cvkit\samples\a.mp4") + "\nfps = 10\n"
    p = tmp_path / "detect.toml"
    p.write_text(cli.render_config("home", cams, data=tmp_path))
    cfg = config.load(p)
    assert cfg.cameras[0].url == r"C:\cvkit\samples\a.mp4" and cfg.cameras[0].is_file
