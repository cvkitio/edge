import socket
import threading

import pytest

from cvkit_detect import config as cfgmod
from cvkit_detect.discover import Found, _digest, rtsp_describe, sdp_codec, to_toml

SDP = "v=0\r\nm=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\n"


def test_expand_encodes_credentials_only_in_userinfo(monkeypatch):
    monkeypatch.setenv("CAMERA_USER", "root")
    monkeypatch.setenv("CAMERA_PASS", "p@ss/w:rd")
    assert cfgmod.expand("rtsp://${CAMERA_USER}:${CAMERA_PASS}@10.0.0.5:554/a?b=1") == \
        "rtsp://root:p%40ss%2Fw%3Ard@10.0.0.5:554/a?b=1"
    assert cfgmod.expand("/data/${CAMERA_USER}") == "/data/root"


def test_expand_missing_variable_is_an_error(monkeypatch):
    monkeypatch.delenv("NOPE", raising=False)
    with pytest.raises(ValueError, match="NOPE"):
        cfgmod.expand("rtsp://${NOPE}@x/")


def test_toml_has_placeholders_never_credentials():
    t = to_toml([Found("10.1.2.3", "axis", "axis-2-3", "/axis-media/media.amp?videocodec=h264", "h264", "M3106",
                       main_path="/axis-media/media.amp")], main=True)
    assert 'url = "rtsp://${CAMERA_USER}:${CAMERA_PASS}@10.1.2.3:554/axis-media/media.amp?videocodec=h264"' in t
    assert "main_url" in t and 'codec = "h264"' in t


def test_sdp_codec():
    assert sdp_codec(SDP) == "h264"
    assert sdp_codec(SDP.replace("H264", "H265")) == "h265"
    assert sdp_codec("v=0") is None


def _fake_rtsp(user, pw):
    """A one-path RTSP server that demands Digest auth like Hikvision and Dahua cameras do: each TCP
    connection gets its own nonce, and an answer is only accepted on the connection that was challenged."""
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(4)
    port = srv.getsockname()[1]

    def conn(c, n):
        chal = f'Digest realm="cam", nonce="nonce{n}"'
        c.settimeout(2)
        try:
            while True:
                req = c.recv(4096).decode()
                if not req:
                    return
                uri = req.split()[1]
                auth = [l for l in req.split("\r\n") if l.lower().startswith("authorization:")]
                if auth and auth[0].split(":", 1)[1].strip() == _digest(user, pw, "DESCRIBE", uri, chal):
                    c.sendall(f"RTSP/1.0 200 OK\r\nCSeq: 2\r\nContent-Length: {len(SDP)}\r\n\r\n{SDP}".encode())
                else:
                    c.sendall(f"RTSP/1.0 401 Unauthorized\r\nCSeq: 1\r\nWWW-Authenticate: {chal}\r\n\r\n".encode())
        except OSError:
            return
        finally:
            c.close()

    def serve():
        srv.settimeout(3)
        n = 0
        try:
            while True:
                c, _ = srv.accept()
                n += 1
                threading.Thread(target=conn, args=(c, n), daemon=True).start()
        except OSError:
            srv.close()

    threading.Thread(target=serve, daemon=True).start()
    return port


def test_describe_with_digest_auth():
    port = _fake_rtsp("root", "secret")
    status, sdp = rtsp_describe("127.0.0.1", "/stream2", "root", "secret", port=port)
    assert status == 200 and sdp_codec(sdp) == "h264"


def test_describe_wrong_password():
    port = _fake_rtsp("root", "secret")
    status, _ = rtsp_describe("127.0.0.1", "/stream2", "root", "nope", port=port)
    assert status == 401


def test_config_with_discover_and_placeholders(tmp_path, monkeypatch):
    monkeypatch.setenv("CAMERA_USER", "u"); monkeypatch.setenv("CAMERA_PASS", "p")
    import cvkit_detect.discover as d
    monkeypatch.setattr(d, "discover", lambda c: [Found("10.9.8.7", "axis", "axis-8-7", "/axis-media/media.amp", "h264")])
    p = tmp_path / "detect.toml"
    p.write_text('site = "s1"\n[discover]\ncidrs = ["10.9.8.0/24"]\n')
    cfg = cfgmod.load(p)
    assert [c.name for c in cfg.cameras] == ["axis-8-7"]
    assert cfg.cameras[0].url == "rtsp://u:p@10.9.8.7:554/axis-media/media.amp"


# -- codec = "auto" --------------------------------------------------------------------------------

def test_stream_codec_asks_the_camera(monkeypatch):
    from cvkit_detect import discover as d
    seen = {}

    def fake(ip, path, user, pw, port=554, timeout=4.0):
        seen.update(ip=ip, path=path, user=user, pw=pw, port=port)
        return 200, SDP.replace("H264", "H265")

    monkeypatch.setattr(d, "rtsp_describe", fake)
    url = "rtsp://viewer:p%40ss@192.0.2.10:8554/axis-media/media.amp?videocodec=h265&fps=10"
    assert d.stream_codec(url) == "h265"
    assert seen == {"ip": "192.0.2.10", "path": "/axis-media/media.amp?videocodec=h265&fps=10",
                    "user": "viewer", "pw": "p@ss", "port": 8554}
    monkeypatch.setattr(d, "rtsp_describe", lambda *a, **k: (0, ""))      # offline
    assert d.stream_codec(url) is None
    assert d.stream_codec("http://192.0.2.10/stream") is None


def test_stream_codec_reads_a_file_sample_entry(tmp_path):
    from cvkit_detect.discover import stream_codec
    (tmp_path / "a.mp4").write_bytes(b"\0" * 64 + b"stsd" + b"\0" * 12 + b"hvc1" + b"\0" * 64)
    (tmp_path / "b.mp4").write_bytes(b"\0" * 64 + b"stsd" + b"\0" * 12 + b"avc1" + b"\0" * 64)
    (tmp_path / "c.mkv").write_bytes(b"\x1a\x45\xdf\xa3" + b"\0" * 32 + b"V_MPEGH/ISO/HEVC" + b"\0" * 8)
    # moov at the end of a long file (not faststart)
    (tmp_path / "d.mp4").write_bytes(b"\0" * (9 << 20) + b"stsd" + b"\0" * 12 + b"hev1")
    (tmp_path / "e.mp4").write_bytes(b"\0" * 128)
    assert [stream_codec(str(tmp_path / f)) for f in ("a.mp4", "b.mp4", "c.mkv", "d.mp4", "e.mp4")] == \
        ["h265", "h264", "h265", "h265", None]
    assert stream_codec(str(tmp_path / "missing.mp4")) is None


def test_resolve_codecs():
    from cvkit_detect.config import Camera, Config, resolve_codecs
    cams = [Camera("a", "rtsp://x/1", codec="auto"),
            Camera("b", "rtsp://x/2", codec="auto", main_url="rtsp://x/2main", main_codec="auto"),
            Camera("c", "rtsp://offline/3", codec="auto", main_url="rtsp://offline/3m", main_codec="auto"),
            Camera("d", "rtsp://x/4", codec="h264")]
    answers = {"rtsp://x/1": "h265", "rtsp://x/2": "h264", "rtsp://x/2main": "h265"}
    asked = []
    resolve_codecs(Config(site="s", cameras=cams), detect=lambda u: asked.append(u) or answers.get(u))
    assert [(c.codec, c.main_codec) for c in cams] == [("h265", ""), ("h264", "h265"), ("h264", "h264"),
                                                       ("h264", "")]
    assert "rtsp://x/4" not in asked                    # explicit codecs are never asked
    with pytest.raises(ValueError):
        Camera("e", "rtsp://x/5", codec="mjpeg")
    with pytest.raises(ValueError):
        Camera("e", "rtsp://x/5", main_codec="vp8")


def test_codec_compare_tool_splits_access_units_without_delimiters():
    """tools/mv_codec_compare.py splits Annex B without AUDs (as GStreamer writes Axis H.265)."""
    import importlib.util
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("mv_codec_compare", root / "tools" / "mv_codec_compare.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    fixtures = root.parent / "emd" / "tests" / "fixtures" / "mvprobe"
    import re
    for name, codec, aud in (("walker_320x180.h264", "h264", rb"\x00?\x00\x00\x01\x09."),
                             ("walker_320x180.h265", "h265", rb"\x00?\x00\x00\x01\x46\x01.")):
        data = (fixtures / name).read_bytes()
        with_aud = tool.access_units(data, codec)
        stripped, n = re.subn(aud, b"", data, flags=re.S)
        assert n == 90
        without = tool.access_units(stripped, codec)
        assert len(with_aud) == len(without) == 90, name
        assert sum(tool.is_key(a, codec) for a in without) == 3


def _fake_axis(monkeypatch, sources: int, dead: set[int] = frozenset()):
    import cvkit_detect.discover as d

    def http_get(ip, path, user, pw, timeout=3.0):
        if "Properties.Image.Resolution" in path:
            return 200, "root.Properties.Image.Resolution=1920x1080,1280x720,640x360\nroot.Brand.ProdNbr=P3738-PLE\n"
        if "group=ImageSource" in path:
            return 200, "".join(f"root.ImageSource.I{i}.Name=Sensor {i}\n" for i in range(sources))
        return 404, ""

    def describe(ip, path, user, pw, port=554, timeout=4.0):
        cam = int(path.rsplit("camera=", 1)[1]) if "camera=" in path else 1
        return (404, "") if cam in dead else (200, "m=video 0 RTP/AVP 96\na=rtpmap:96 H264/90000\n")

    monkeypatch.setattr(d, "http_get", http_get)
    monkeypatch.setattr(d, "rtsp_describe", describe)
    return d


def test_axis_multisensor_gives_one_stream_per_sensor(monkeypatch):
    d = _fake_axis(monkeypatch, sources=4)
    found = d.identify("192.168.1.9", "u", "p")
    assert [f.name for f in found] == ["axis-1-9", "axis-1-9-2", "axis-1-9-3", "axis-1-9-4"]
    assert "camera=" not in found[0].path                  # sensor 1 keeps its URL, so its history carries on
    assert found[3].path.endswith("&camera=4") and found[3].main_path.endswith("&camera=4")
    assert all(f.model == "P3738-PLE" for f in found)


def test_axis_single_sensor_and_unconfirmed_sensors(monkeypatch):
    assert [f.name for f in _fake_axis(monkeypatch, sources=1).identify("192.168.1.5", "u", "p")] == ["axis-1-5"]
    d = _fake_axis(monkeypatch, sources=2, dead={2})       # a sensor that won't stream is left out
    assert [f.name for f in d.identify("192.168.1.5", "u", "p")] == ["axis-1-5"]
