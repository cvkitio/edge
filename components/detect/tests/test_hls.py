"""HLS for clips (hls.py): parameter sets, boxes, segment cuts, playlists, and real streams checked by ffprobe.

ffmpeg/ffprobe (with libx264/libx265) are test tooling only: they make sample streams and check what hls.py
writes. Nothing here ships them; the edge writes the boxes itself.
"""

import json
import os
import shutil
import struct
import subprocess

import pytest

from cvkit_detect import hls

SPS_1080 = bytes.fromhex("674d4028d900780227e5c044000003000400000300503c60c920")   # x264 main, 1920x1080 (cropped)
PPS_1080 = bytes.fromhex("68ebc3cb20")
VPS_720 = bytes.fromhex("40010c01ffff01600000030090000003000003005d928090")
SPS_720 = bytes.fromhex("42010101600000030090000003000003005da00280802d16592a4932bc05a02000000300200000030141")
PPS_720 = bytes.fromhex("4401c172b46240")


def boxes(data: bytes, off: int = 0, end: int | None = None) -> list[tuple[bytes, int, int]]:
    """Top-level boxes: (type, payload start, box end)."""
    out, end = [], len(data) if end is None else end
    while off < end:
        size, kind = struct.unpack(">I4s", data[off:off + 8])
        out.append((kind, off + 8, off + size))
        off += size
    return out


def test_split_nals_handles_3_and_4_byte_start_codes():
    au = b"\x00\x00\x00\x01\x09\xf0" + b"\x00\x00\x01\x67\x42\x00" + b"\x00\x00\x00\x01\x65\x88\x84\x00"
    assert hls.split_nals(au) == [b"\x09\xf0", b"\x67\x42", b"\x65\x88\x84"]
    assert [hls.nal_type(n, "h264") for n in hls.split_nals(au)] == [9, 7, 5]


def test_h264_sps_size_with_cropping_and_codecs_string():
    i = hls.h264_sps_info(SPS_1080)
    assert (i["width"], i["height"], i["codecs"]) == (1920, 1080, "avc1.4d4028")


def test_h265_sps_size_and_codecs_string():
    i = hls.h265_sps_info(SPS_720)
    assert (i["width"], i["height"]) == (1280, 720)
    assert i["codecs"] == "hvc1.1.6.L93.90"      # Main, compat flags reversed, Main tier level 3.1, constraints


def test_init_segment_boxes():
    init, info = hls.init_segment("h264", {"sps": SPS_1080, "pps": PPS_1080})
    assert [b[0] for b in boxes(init)] == [b"ftyp", b"moov"]
    assert b"avcC" in init and b"mvex" in init and b"trex" in init
    init, info = hls.init_segment("h265", {"vps": VPS_720, "sps": SPS_720, "pps": PPS_720})
    assert b"hvc1" in init and b"hvcC" in init and info["width"] == 1280
    with pytest.raises(ValueError):
        hls.init_segment("h264", {"sps": SPS_1080})


def test_media_segment_data_offset_points_at_the_samples():
    samples = [(b"\x00\x00\x00\x02\x65\x01", 9000, True), (b"\x00\x00\x00\x03\x41\x02\x03", 9000, False)]
    seg = hls.media_segment(3, 90_000, samples)
    (moof, mo, me), (mdat, do, de) = boxes(seg)
    assert (moof, mdat) == (b"moof", b"mdat")
    i = seg.index(b"trun")
    count, offset = struct.unpack(">Ii", seg[i + 8:i + 16])
    assert count == 2 and offset == do - (mo - 8)            # from the start of the moof to the first sample
    assert seg[do:de] == samples[0][0] + samples[1][0]
    j = seg.index(b"tfdt")
    assert struct.unpack(">Q", seg[j + 8:j + 16])[0] == 90_000


def test_segments_cut_at_keyframes_whole_gops():
    # keyframes every 0.7 s: with segment_s 1.0, a segment ends at the first keyframe 1.0 s or more after its start
    frames = [(i * 0.1, b"", i % 7 == 0) for i in range(30)]
    b = hls.segment_bounds(frames, 1.0)
    assert b == [(0, 14), (14, 28), (28, 30)]
    assert all(frames[a][2] for a, _ in b)
    assert hls.segment_bounds(frames, 0.5) == [(0, 7), (7, 14), (14, 21), (21, 28), (28, 30)]


def test_frame_ticks_are_monotonic_and_sum_exactly():
    frames = [(10.0, b"", True), (10.1, b"", False), (10.1, b"", False), (10.25, b"", False)]
    t = hls.frame_ticks(frames, 9.5)
    assert t[0] == 45_000 and all(b > a for a, b in zip(t, t[1:]))
    assert len(t) == len(frames) + 1


def test_playlists():
    segs = [{"name": "seg00000.m4s", "duration": 1.0, "start": 1_766_000_000.0},
            {"name": "seg00001.m4s", "duration": 2.4, "start": 1_766_000_001.0}]
    m = hls.media_playlist(segs)
    assert "#EXT-X-TARGETDURATION:3" in m and "#EXT-X-PLAYLIST-TYPE:VOD" in m and m.rstrip().endswith("#EXT-X-ENDLIST")
    assert '#EXT-X-MAP:URI="init.mp4"' in m
    assert "#EXT-X-PROGRAM-DATE-TIME:2025-12-17T19:33:21.000Z" in m
    assert "#EXTINF:2.400," in m
    master = hls.master_playlist([{"name": "sub", "bandwidth": 900_000, "average_bandwidth": 700_000, "width": 640,
                                   "height": 360, "codecs": "avc1.4d401e", "fps": 10}])
    assert 'BANDWIDTH=900000,AVERAGE-BANDWIDTH=700000,RESOLUTION=640x360,CODECS="avc1.4d401e"' in master
    assert master.splitlines()[-1] == "sub/index.m3u8"       # relative: the console's auth applies to it too


# ---- real streams -------------------------------------------------------------------------------------------
def encode(tmp, codec: str, size: str, seconds: float = 4, gop: int = 10) -> str:
    out = os.path.join(tmp, f"s.{codec}")
    enc = ["-c:v", "libx264", "-x264-params", "aud=1"] if codec == "h264" else \
        ["-c:v", "libx265", "-x265-params", "aud=1:log-level=error"]
    r = subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"testsrc=size={size}:rate=10",
                        "-t", str(seconds), "-g", str(gop), "-bf", "0", "-pix_fmt", "yuv420p", *enc, out],
                       capture_output=True)
    if r.returncode:
        pytest.skip(f"ffmpeg can't make a {codec} sample here")
    return out


def access_units(path: str, codec: str, t0: float, fps: float = 10) -> list:
    """Annex B file -> (t, au, key), split at the access unit delimiters the encoder was asked for."""
    aud, keys = (35, set(range(16, 22))) if codec == "h265" else (9, {5})
    data, out, cur = open(path, "rb").read(), [], []
    for nal in hls.split_nals(data):
        if hls.nal_type(nal, codec) == aud and cur:
            out.append(cur)
            cur = []
        cur.append(nal)
    out.append(cur)
    return [(t0 + i / fps, b"".join(b"\x00\x00\x00\x01" + n for n in au),
             any(hls.nal_type(n, codec) in keys for n in au)) for i, au in enumerate(out)]


needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg")


def probe(path: str, *args: str) -> dict:
    r = subprocess.run(["ffprobe", "-v", "error", "-of", "json", *args, path], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@needs_ffmpeg
def test_two_renditions_play_with_ffprobe(tmp_path):
    sub = access_units(encode(tmp_path, "h264", "640x360"), "h264", 1_766_000_000.0)
    main = access_units(encode(tmp_path, "h265", "1280x720"), "h265", 1_766_000_000.04)
    d = str(tmp_path / "c.hls")
    h = hls.write_clip_hls(d, {"main": (main, "h265"), "sub": (sub, "h264")}, 1.0)
    assert [r["name"] for r in h["renditions"]] == ["sub", "main"]          # lowest first
    assert not os.path.exists(d + ".part")
    assert h["origin"] == 1_766_000_000.0
    for r in h["renditions"]:
        assert len(r["segments"]) == 4 and all(abs(s["duration"] - 1.0) < 0.06 for s in r["segments"])
        p = probe(os.path.join(d, r["name"], "index.m3u8"), "-count_frames", "-show_entries",
                  "stream=codec_name,width,height,nb_read_frames")["streams"][0]
        assert (p["width"], p["height"], int(p["nb_read_frames"])) == (r["width"], r["height"], 40)
        assert p["codec_name"] == {"h264": "h264", "h265": "hevc"}[r["codec"]]
    master = open(os.path.join(d, "master.m3u8")).read()
    assert 'RESOLUTION=640x360,CODECS="avc1.' in master and 'RESOLUTION=1280x720,CODECS="hvc1.' in master
    assert len(probe(os.path.join(d, "master.m3u8"), "-show_entries", "stream=width")["streams"]) >= 2
    # the shared timeline: main's first segment starts 40 ms after the origin
    pk = probe(os.path.join(d, "main", "index.m3u8"), "-show_entries", "packet=dts_time")["packets"]
    assert abs(float(pk[0]["dts_time"]) - 0.04) < 0.002


@needs_ffmpeg
def test_rendition_without_parameter_sets_is_left_out(tmp_path):
    sub = access_units(encode(tmp_path, "h264", "320x180", seconds=2), "h264", 100.0)
    bad = [(100.0, b"\x00\x00\x01\x65\x00", True), (100.1, b"\x00\x00\x01\x41\x00", False)]
    h = hls.write_clip_hls(str(tmp_path / "c.hls"), {"sub": (sub, "h264"), "main": (bad, "h264")})
    assert [r["name"] for r in h["renditions"]] == ["sub"] and "main" in h["errors"]
    with pytest.raises(ValueError):
        hls.write_clip_hls(str(tmp_path / "d.hls"), {"main": (bad, "h264")})
    assert not os.path.exists(tmp_path / "d.hls") and not os.path.exists(tmp_path / "d.hls.part")
