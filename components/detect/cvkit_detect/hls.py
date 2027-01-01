"""HLS for event clips: fragmented MP4 (CMAF) segments and playlists, written in pure Python.

The clip buffer already holds the camera's encoded access units (Annex B byte stream, parameter sets in band),
so a rendition is just re-boxed, never decoded or re-encoded:

    <clip>.hls/master.m3u8              one variant per rendition, lowest first (players start there)
    <clip>.hls/<rendition>/init.mp4     ftyp + moov (avcC / hvcC from the stream's own SPS/PPS/VPS)
    <clip>.hls/<rendition>/seg00000.m4s moof + mdat, whole GOPs, cut at the first keyframe after segment_s
    <clip>.hls/<rendition>/index.m3u8   VOD media playlist with EXT-X-PROGRAM-DATE-TIME per segment

Every rendition's decode times count from one origin (the earliest first frame of the clip), so the sub-stream
and the main stream share a timeline and a player can switch between them. Frame times are the arrival times,
like the progressive MP4 (no B-frame reordering: IP cameras send none in practice).

Why not GStreamer here: the progressive MP4 uses mp4mux, but cutting fragments exactly at keyframes and emitting
playlists needs splitmuxsink/hlssink2 (not in the slim image) or cmafmux (gst-plugins-rs, absent on the Pi).
Writing the boxes is ~300 lines, behaves the same on every box, and is unit-tested without GStreamer.
"""

from __future__ import annotations

import datetime as dt
import math
import os
import shutil
import struct

TIMESCALE = 90_000
H264_PARAM = {7: "sps", 8: "pps"}
H265_PARAM = {32: "vps", 33: "sps", 34: "pps"}
H264_DROP = {7, 8, 9}             # SPS, PPS, AUD: parameter sets go in avcC, AUDs are not wanted in MP4
H265_DROP = {32, 33, 34, 35}      # VPS, SPS, PPS, AUD


# ---- NAL units and parameter sets -----------------------------------------------------------------------------
def split_nals(au: bytes) -> list[bytes]:
    """Annex B access unit -> NAL units (start codes and trailing zero bytes removed)."""
    out, i, n = [], au.find(b"\x00\x00\x01"), len(au)
    while 0 <= i < n:
        s = i + 3
        j = au.find(b"\x00\x00\x01", s)
        e = n if j < 0 else j
        nal = au[s:e].rstrip(b"\x00")
        if nal:
            out.append(nal)
        i = j
    return out


def nal_type(nal: bytes, codec: str) -> int:
    return (nal[0] >> 1) & 0x3F if codec == "h265" else nal[0] & 0x1F


def _rbsp(nal: bytes) -> bytes:
    """Remove emulation prevention bytes (00 00 03 -> 00 00)."""
    return nal.replace(b"\x00\x00\x03", b"\x00\x00")


class _Bits:
    def __init__(self, data: bytes):
        self.d, self.p = data, 0

    def u(self, n: int) -> int:
        v = 0
        for _ in range(n):
            byte = self.d[self.p >> 3] if (self.p >> 3) < len(self.d) else 0
            v = (v << 1) | ((byte >> (7 - (self.p & 7))) & 1)
            self.p += 1
        return v

    def ue(self) -> int:
        z = 0
        while self.u(1) == 0:
            z += 1
            if z > 31:
                raise ValueError("bad exp-Golomb code")
        return (1 << z) - 1 + self.u(z)

    def se(self) -> int:
        k = self.ue()
        return (k + 1) // 2 if k & 1 else -(k // 2)


def h264_sps_info(sps: bytes) -> dict:
    """Width, height and what avcC needs from an H.264 SPS NAL (header byte included)."""
    b = _Bits(_rbsp(sps[1:]))
    profile, compat, level = b.u(8), b.u(8), b.u(8)
    b.ue()
    chroma, depth_l, depth_c = 1, 0, 0
    if profile in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
        chroma = b.ue()
        if chroma == 3:
            b.u(1)
        depth_l, depth_c = b.ue(), b.ue()
        b.u(1)
        if b.u(1):   # seq_scaling_matrix_present_flag
            for i in range(8 if chroma != 3 else 12):
                if b.u(1):
                    last = nxt = 8
                    for _ in range(16 if i < 6 else 64):
                        if nxt:
                            nxt = (last + b.se() + 256) % 256
                        last = nxt or last
    b.ue()                      # log2_max_frame_num_minus4
    poc = b.ue()
    if poc == 0:
        b.ue()
    elif poc == 1:
        b.u(1)
        b.se()
        b.se()
        for _ in range(b.ue()):
            b.se()
    b.ue()
    b.u(1)
    w_mbs, h_units = b.ue() + 1, b.ue() + 1
    frame_mbs_only = b.u(1)
    if not frame_mbs_only:
        b.u(1)
    b.u(1)
    cl = cr = ct = cb = 0
    if b.u(1):
        cl, cr, ct, cb = b.ue(), b.ue(), b.ue(), b.ue()
    sub_w, sub_h = {0: (1, 1), 1: (2, 2), 2: (2, 1), 3: (1, 1)}.get(chroma, (2, 2))
    cx = 1 if chroma == 0 else sub_w
    cy = (2 - frame_mbs_only) * (1 if chroma == 0 else sub_h)
    return {"profile": profile, "compat": compat, "level": level, "chroma": chroma, "depth_l": depth_l,
            "depth_c": depth_c, "width": w_mbs * 16 - cx * (cl + cr),
            "height": (2 - frame_mbs_only) * h_units * 16 - cy * (ct + cb),
            "codecs": f"avc1.{profile:02x}{compat:02x}{level:02x}"}


def h265_sps_info(sps: bytes) -> dict:
    """Width, height and the profile_tier_level fields hvcC and the CODECS string need, from an H.265 SPS."""
    b = _Bits(_rbsp(sps[2:]))
    b.u(4)
    max_sub = b.u(3)
    nested = b.u(1)
    space, tier, profile = b.u(2), b.u(1), b.u(5)
    compat = b.u(32)
    constraint = b.u(48)
    level = b.u(8)
    sub_prof, sub_lvl = [], []
    for _ in range(max_sub):
        sub_prof.append(b.u(1))
        sub_lvl.append(b.u(1))
    if max_sub:
        for _ in range(max_sub, 8):
            b.u(2)
    for i in range(max_sub):
        if sub_prof[i]:
            b.u(88)
        if sub_lvl[i]:
            b.u(8)
    b.ue()
    chroma = b.ue()
    if chroma == 3:
        b.u(1)
    w, h = b.ue(), b.ue()
    if b.u(1):
        sub_w, sub_h = {1: (2, 2), 2: (2, 1)}.get(chroma, (1, 1))
        l_, r_, t_, b_ = b.ue(), b.ue(), b.ue(), b.ue()
        w -= sub_w * (l_ + r_)
        h -= sub_h * (t_ + b_)
    depth_l, depth_c = b.ue(), b.ue()
    # ISO/IEC 14496-15 Annex E: hvc1.<space><profile>.<compat, bit-reversed, hex>.<tier><level>.<constraint bytes>
    rev = int(f"{compat:032b}"[::-1], 2)
    cbytes = constraint.to_bytes(6, "big").rstrip(b"\x00")
    codecs = (f"hvc1.{'' if space == 0 else 'ABC'[space - 1]}{profile}.{rev:x}.{'H' if tier else 'L'}{level}"
              + "".join(f".{x:x}" for x in cbytes))
    return {"space": space, "tier": tier, "profile": profile, "compat": compat, "constraint": constraint,
            "level": level, "chroma": chroma, "depth_l": depth_l, "depth_c": depth_c, "width": w, "height": h,
            "max_sub": max_sub, "nested": nested, "codecs": codecs}


def parameter_sets(frames: list, codec: str) -> dict[str, bytes]:
    """The first VPS/SPS/PPS seen in a rendition's access units."""
    kinds = H265_PARAM if codec == "h265" else H264_PARAM
    found: dict[str, bytes] = {}
    for _, au, _ in frames:
        for nal in split_nals(au):
            k = kinds.get(nal_type(nal, codec))
            if k and k not in found:
                found[k] = nal
        if len(found) == len(kinds):
            break
    return found


# ---- boxes ----------------------------------------------------------------------------------------------------
def box(kind: bytes, *payload: bytes) -> bytes:
    body = b"".join(payload)
    return struct.pack(">I4s", 8 + len(body), kind) + body


def full(kind: bytes, version: int, flags: int, *payload: bytes) -> bytes:
    return box(kind, struct.pack(">I", (version << 24) | flags), *payload)


MATRIX = struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)


def avcc(sps: bytes, pps: bytes, info: dict) -> bytes:
    body = bytes([1, info["profile"], info["compat"], info["level"], 0xFF, 0xE1]) + struct.pack(">H", len(sps)) + sps
    body += bytes([1]) + struct.pack(">H", len(pps)) + pps
    if info["profile"] in (100, 110, 122, 144):
        body += bytes([0xFC | info["chroma"], 0xF8 | info["depth_l"], 0xF8 | info["depth_c"], 0])
    return box(b"avcC", body)


def hvcc(vps: bytes, sps: bytes, pps: bytes, info: dict) -> bytes:
    body = bytes([1, (info["space"] << 6) | (info["tier"] << 5) | info["profile"]])
    body += struct.pack(">I", info["compat"]) + info["constraint"].to_bytes(6, "big") + bytes([info["level"]])
    body += struct.pack(">HBBBBHB", 0xF000, 0xFC, 0xFC | info["chroma"], 0xF8 | info["depth_l"],
                        0xF8 | info["depth_c"], 0,
                        ((info["max_sub"] + 1) << 3) | (info["nested"] << 2) | 3)
    body += bytes([3])
    for t, nal in ((32, vps), (33, sps), (34, pps)):
        body += bytes([0x80 | t]) + struct.pack(">HH", 1, len(nal)) + nal
    return box(b"hvcC", body)


def init_segment(codec: str, params: dict[str, bytes]) -> tuple[bytes, dict]:
    """ftyp + moov for one video track. Returns (bytes, info) with width, height and the CODECS string."""
    if codec == "h265":
        if not all(k in params for k in ("vps", "sps", "pps")):
            raise ValueError("no VPS/SPS/PPS in the H.265 stream")
        info = h265_sps_info(params["sps"])
        cfg, entry = hvcc(params["vps"], params["sps"], params["pps"], info), b"hvc1"
    else:
        if not all(k in params for k in ("sps", "pps")):
            raise ValueError("no SPS/PPS in the H.264 stream")
        info = h264_sps_info(params["sps"])
        cfg, entry = avcc(params["sps"], params["pps"], info), b"avc1"
    w, h = info["width"], info["height"]
    sample_entry = box(entry, bytes(6), struct.pack(">HHH3IHHIIIH", 1, 0, 0, 0, 0, 0, w, h, 0x480000, 0x480000, 0, 1),
                       bytes(32), struct.pack(">Hh", 0x18, -1), cfg)
    stbl = box(b"stbl", full(b"stsd", 0, 0, struct.pack(">I", 1), sample_entry), full(b"stts", 0, 0, bytes(4)),
               full(b"stsc", 0, 0, bytes(4)), full(b"stsz", 0, 0, bytes(8)), full(b"stco", 0, 0, bytes(4)))
    minf = box(b"minf", full(b"vmhd", 0, 1, bytes(8)),
               box(b"dinf", full(b"dref", 0, 0, struct.pack(">I", 1), full(b"url ", 0, 1))), stbl)
    mdia = box(b"mdia", full(b"mdhd", 0, 0, struct.pack(">IIIIHH", 0, 0, TIMESCALE, 0, 0x55C4, 0)),
               full(b"hdlr", 0, 0, struct.pack(">I4s3I", 0, b"vide", 0, 0, 0), b"VideoHandler\x00"), minf)
    tkhd = full(b"tkhd", 0, 3, struct.pack(">IIIII", 0, 0, 1, 0, 0), bytes(8), struct.pack(">hhhH", 0, 0, 0, 0),
                MATRIX, struct.pack(">II", w << 16, h << 16))
    mvhd = full(b"mvhd", 0, 0, struct.pack(">IIIIIH", 0, 0, TIMESCALE, 0, 0x10000, 0x100), bytes(10), MATRIX,
                bytes(24), struct.pack(">I", 2))
    mvex = box(b"mvex", full(b"trex", 0, 0, struct.pack(">IIIII", 1, 1, 0, 0, 0)))
    ftyp = box(b"ftyp", b"iso6", struct.pack(">I", 0), b"iso6cmfcmp41dash")
    return ftyp + box(b"moov", mvhd, box(b"trak", tkhd, mdia), mvex), info


def media_segment(seq: int, base: int, samples: list[tuple[bytes, int, bool]]) -> bytes:
    """moof + mdat: samples are (length-prefixed NAL data, duration in TIMESCALE units, keyframe)."""
    entries = b"".join(struct.pack(">III", d, len(data), 0x02000000 if key else 0x01010000)
                       for data, d, key in samples)
    n = len(samples)

    def moof(offset: int) -> bytes:
        trun = full(b"trun", 0, 0x000701, struct.pack(">Ii", n, offset), entries)
        traf = box(b"traf", full(b"tfhd", 0, 0x020000, struct.pack(">I", 1)),
                   full(b"tfdt", 1, 0, struct.pack(">Q", base)), trun)
        return box(b"moof", full(b"mfhd", 0, 0, struct.pack(">I", seq)), traf)

    size = len(moof(0))
    return moof(size + 8) + box(b"mdat", *(data for data, _, _ in samples))


def to_sample(au: bytes, codec: str) -> bytes:
    drop = H265_DROP if codec == "h265" else H264_DROP
    return b"".join(struct.pack(">I", len(nal)) + nal for nal in split_nals(au) if nal_type(nal, codec) not in drop)


# ---- segmenting and playlists ---------------------------------------------------------------------------------
def segment_bounds(frames: list, segment_s: float) -> list[tuple[int, int]]:
    """[start, end) frame index ranges: each starts at a keyframe and holds whole GOPs, cut at the first keyframe
    at least segment_s after the segment's start. frames are (t, au, key) and must start at a keyframe."""
    out, start = [], 0
    for i in range(1, len(frames)):
        t, _, key = frames[i]
        if key and t - frames[start][0] >= segment_s - 1e-6:
            out.append((start, i))
            start = i
    if frames:
        out.append((start, len(frames)))
    return out


def frame_ticks(frames: list, origin: float) -> list[int]:
    """Decode time of every frame in TIMESCALE units from origin, plus one past the end (the last frame lasts as
    long as the one before it). Rounded once, so durations add up exactly and nothing drifts."""
    ticks = [round((t - origin) * TIMESCALE) for t, _, _ in frames]
    for i in range(1, len(ticks)):            # arrival times can tie; every sample needs a duration
        if ticks[i] <= ticks[i - 1]:
            ticks[i] = ticks[i - 1] + 1
    last = ticks[-1] - ticks[-2] if len(ticks) > 1 else TIMESCALE // 10
    return ticks + [ticks[-1] + max(1, last)]


def iso(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(t * 1000) % 1000:03d}Z"


def media_playlist(segments: list[dict], init: str = "init.mp4") -> str:
    """VOD media playlist. segments: {"name", "duration", "start"(epoch s)}."""
    target = max(1, math.ceil(max(s["duration"] for s in segments) - 1e-3)) if segments else 1
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", f"#EXT-X-TARGETDURATION:{target}", "#EXT-X-MEDIA-SEQUENCE:0",
             "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-INDEPENDENT-SEGMENTS", f'#EXT-X-MAP:URI="{init}"']
    for s in segments:
        lines += [f"#EXT-X-PROGRAM-DATE-TIME:{iso(s['start'])}", f"#EXTINF:{s['duration']:.3f},", s["name"]]
    return "\n".join(lines + ["#EXT-X-ENDLIST", ""])


def master_playlist(renditions: list[dict]) -> str:
    """renditions (lowest first): {"name", "bandwidth", "average_bandwidth", "width", "height", "codecs", "fps"}."""
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-INDEPENDENT-SEGMENTS"]
    for r in renditions:
        lines += [f'#EXT-X-STREAM-INF:BANDWIDTH={r["bandwidth"]},AVERAGE-BANDWIDTH={r["average_bandwidth"]},'
                  f'RESOLUTION={r["width"]}x{r["height"]},CODECS="{r["codecs"]}",FRAME-RATE={r["fps"]:.3f}',
                  f'{r["name"]}/index.m3u8']
    return "\n".join(lines + [""])


def write_rendition(d: str, name: str, frames: list, codec: str, origin: float, segment_s: float) -> dict:
    """Write init.mp4, the segments and index.m3u8 for one rendition into d/name; returns its summary."""
    if not frames or not frames[0][2]:
        raise ValueError(f"{name}: no frames, or not starting at a keyframe")
    init, info = init_segment(codec, parameter_sets(frames, codec))
    out = os.path.join(d, name)
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "init.mp4"), "wb") as f:
        f.write(init)
    ticks = frame_ticks(frames, origin)
    segs, peak, total = [], 0.0, 0
    for k, (a, b) in enumerate(segment_bounds(frames, segment_s)):
        samples = [(to_sample(frames[i][1], codec), ticks[i + 1] - ticks[i], frames[i][2]) for i in range(a, b)]
        data = media_segment(k + 1, ticks[a], samples)
        seg = f"seg{k:05d}.m4s"
        with open(os.path.join(out, seg), "wb") as f:
            f.write(data)
        dur = (ticks[b] - ticks[a]) / TIMESCALE
        segs.append({"name": seg, "duration": round(dur, 3), "bytes": len(data), "start": round(frames[a][0], 3)})
        peak = max(peak, len(data) * 8 / max(dur, 0.1))
        total += len(data)
    span = (ticks[-1] - ticks[0]) / TIMESCALE
    with open(os.path.join(out, "index.m3u8"), "w") as f:
        f.write(media_playlist(segs))
    return {"name": name, "codec": codec, "codecs": info["codecs"], "width": info["width"], "height": info["height"],
            "fps": round(len(frames) / span, 3) if span > 0 else 0.0,
            "bandwidth": int(peak) + 1, "average_bandwidth": int(total * 8 / max(span, 0.1)) + 1,
            "start": round(frames[0][0], 3), "duration": round(span, 3), "init_bytes": len(init), "segments": segs}


def write_clip_hls(hls_dir: str, renditions: dict[str, tuple[list, str]], segment_s: float = 1.0) -> dict:
    """renditions: name -> (frames, codec). Writes into hls_dir + ".part", then renames it into place.
    A rendition that can't be written (no parameter sets yet) is left out; raises only if none can be."""
    part = hls_dir + ".part"
    shutil.rmtree(part, ignore_errors=True)
    os.makedirs(part)
    origin = min(fr[0][0] for fr, _ in renditions.values() if fr)
    done, errors = [], {}
    for name, (frames, codec) in renditions.items():
        try:
            done.append(write_rendition(part, name, frames, codec, origin, segment_s))
        except (ValueError, IndexError) as ex:
            shutil.rmtree(os.path.join(part, name), ignore_errors=True)
            errors[name] = str(ex)
    if not done:
        shutil.rmtree(part, ignore_errors=True)
        raise ValueError("; ".join(f"{k}: {v}" for k, v in errors.items()) or "no renditions")
    done.sort(key=lambda r: (r["width"] * r["height"], r["bandwidth"]))   # lowest first: players start there
    with open(os.path.join(part, "master.m3u8"), "w") as f:
        f.write(master_playlist(done))
    shutil.rmtree(hls_dir, ignore_errors=True)
    os.replace(part, hls_dir)
    return {"origin": round(origin, 3), "segment_s": segment_s, "renditions": done,
            **({"errors": errors} if errors else {})}
