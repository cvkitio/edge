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
    """A one-path RTSP server that demands Digest auth."""
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(4)
    port = srv.getsockname()[1]

    def serve():
        for _ in range(2):
            c, _ = srv.accept()
            req = c.recv(4096).decode()
            uri = req.split()[1]
            auth = [l for l in req.split("\r\n") if l.lower().startswith("authorization:")]
            chal = 'Digest realm="cam", nonce="abc123"'
            if auth and auth[0].split(":", 1)[1].strip() == _digest(user, pw, "DESCRIBE", uri, chal):
                c.sendall(f"RTSP/1.0 200 OK\r\nCSeq: 2\r\nContent-Length: {len(SDP)}\r\n\r\n{SDP}".encode())
            else:
                c.sendall(f"RTSP/1.0 401 Unauthorized\r\nCSeq: 1\r\nWWW-Authenticate: {chal}\r\n\r\n".encode())
            c.close()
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
