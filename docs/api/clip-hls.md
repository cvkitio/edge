# Event clips: recording, HLS and playback

How an event clip gets from the camera to a screen, and the HTTP endpoints a player (the console page, the
viewer app) uses. In short: the edge box records the sub-stream and, when the camera has one, its
full-resolution main stream side by side. It writes each as HLS (fragmented MP4 segments of about 1 s). The
console fetches one segment at a time from the edge, so playback starts after the first segment, on the
sub-stream, and steps up to full resolution as the link allows.

## Pipeline

```
camera ──sub-stream (url)──▶ cvkit-detect ── detection (Tier 0/1)
   │                           │
   └──main stream (main_url)──▶│ clip buffers, one per rendition, compressed only (never decoded)
                               ▼
              <clips dir>/<site>/<camera>/<name>.mp4    progressive MP4 of the best rendition (mp4mux)
                                          <name>.hls/   HLS: master.m3u8, sub/…, main/…
                                          <name>.json   metadata, written last
                               │  NATS request/reply over the leaf link (often 4G)
                               ▼
                         cvkit-console  ── disk cache (LRU) ──▶ browser / viewer app (HTTP, console auth)
```

1. **Buffers.** Each camera keeps the last `pre_s` seconds of every rendition in memory, from a keyframe.
   When an event starts, the buffers and everything after them are kept until `post_s` after the last event in
   the clip ends (at most `max_s`).
2. **Writing.** No re-encoding and no transcoding: access units are only re-boxed.
   - `<name>.mp4`: GStreamer `appsrc ! h26Xparse ! mp4mux faststart=true`. It holds the main stream when
     there is one, as before, for download, frame stepping (`/clip/frames`) and older consoles.
   - `<name>.hls/<rendition>/`: `init.mp4` (ftyp + moov with avcC/hvcC built from the stream's own parameter
     sets), `seg00000.m4s`… (moof + mdat, whole GOPs, cut at the first keyframe at least `segment_s` after
     the segment's start), and `index.m3u8` (VOD, `EXT-X-TARGETDURATION`, `EXT-X-PROGRAM-DATE-TIME` per
     segment from the capture time). `master.m3u8` lists the renditions, lowest first. Decode times in every
     rendition count from one origin (the clip's earliest frame), so the renditions share a timeline.
     These boxes are written by `components/detect/cvkit_detect/hls.py` in pure Python. The slim image has no
     `splitmuxsink`/`hlssink2`, and the Pi has no `cmafmux`, so writing the boxes in Python behaves the same on
     every box.
   - A rendition is left out if it is empty, doesn't start at a keyframe, has no parameter sets, or covers less
     than half the clip (for example, the main stream dropped mid-clip).
3. **Pruning.** `max_total_mb` covers everything: the oldest clips go first, with the MP4, the HLS folder and
   the json together.

## Edge configuration

```toml
[clips]
renditions = "auto"   # auto = both: sub-stream + main stream for cameras with main_url | "sub" | "main"
hls = true            # write HLS next to the MP4
segment_s = 1.0       # target segment length (whole GOPs: a 2 s GOP gives 2 s segments)
max_total_mb = 4000

[[camera]]
name = "driveway"
url = "rtsp://viewer:${CAMERA_PASS}@camera.local:554/Streaming/Channels/102"       # sub-stream: detection
main_url = "rtsp://viewer:${CAMERA_PASS}@camera.local:554/Streaming/Channels/101"  # main stream: clips only
main_codec = "auto"   # h264 | h265 | auto; default: same as codec
```

A camera without `main_url` records the sub-stream only. `renditions = "main"` is the old behaviour: only the
main stream, or the sub-stream for a clip when the main stream had nothing. `renditions = "sub"` doesn't open
the main stream at all.

Ask the camera for a short keyframe interval on both streams (1 s, or I-frame interval = fps). Segments
can't be shorter than one GOP, so the GOP length sets how soon playback can start.

### Cost

| | Before (main only) | Both renditions |
|---|---|---|
| Camera → edge (LAN) | main stream while running | the same: the sub-stream is already pulled for detection |
| Edge RAM per camera | main: `pre_s` + 1 GOP; up to `max_s` during a clip | + the sub-stream's buffer (small) |
| Edge disk per clip | main MP4 | main MP4 + main HLS + sub HLS ≈ 2 × main + sub |
| Edge CPU | mp4mux | + re-boxing in Python (no decode; about a millisecond per frame) |
| Edge → hub link | the whole MP4 when someone opens the clip | only the segments played: sub first, main if the link keeps up |

For example, a 16 s clip with a 4 Mbit/s main stream and a 0.5 Mbit/s sub-stream is about 8 MB today and about
17 MB with both renditions. Keep `max_total_mb` the same and the box keeps about half as many clips; raise it to
keep the same number.

## Edge NATS API

The subjects are not stored, and nothing crosses the link unless someone asks for it.

| Subject | Request | Reply |
|---|---|---|
| `edge.clips.<site>.<camera>` | `{"since": ts}` | JSON list of clip metadata. Newer edges add `hls`: `{dir, origin, segment_s, renditions: [{name, codec, codecs, width, height, fps, bandwidth, average_bandwidth, start, duration, init_bytes, segments: [{name, duration, bytes, start}]}]}` |
| `edge.clip.<site>.<camera>` | `{"file", "offset", "size"}` | up to 512 KB of the file; headers `Cvkit-Total` (file size) and `Content-Type`, or `Cvkit-Error` |

`file` is the clip's `file` (the MP4), or a file of its HLS folder: `<hls.dir>/master.m3u8`,
`<hls.dir>/<rendition>/init.mp4`, `…/seg00003.m4s`, `…/index.m3u8`. The path check
(`clips.resolve_clip_file`) serves only that camera's MP4s and the `init.mp4`, `.m4s` and `.m3u8` files inside
its `.hls` folders. It never serves json, part files, other cameras' files, or symlinks that point out of the
folder.

Compatibility: older edges list clips without `hls`, so the console uses the MP4 for them. Older consoles ignore
`hls` and keep fetching the MP4, which is still written.

## Console HTTP API

All of these sit behind the console's own sign-in (basic auth or the OIDC cookie). They have the same role and
site checks as the rest of `/api/events/{eid}/…`: a person limited to some sites gets 404 for another site's
event. Every URL inside a playlist is relative, so segment requests carry the same credentials.

| Endpoint | What |
|---|---|
| `GET /api/events/{eid}/hls` | JSON for the player: `master` (relative URL), `start` (the timeline origin, epoch s), `mp4_start`, `renditions` (lowest first: `name`, `label` such as "360p" or "1440p (full)", `width`, `height`, `bandwidth`, `codecs`, `fps`, `playlist`). **404 with `X-Clip-Fallback: clip`** when the edge writes no HLS: play `clip` instead |
| `GET /api/events/{eid}/hls/master.m3u8` | multivariant playlist (`BANDWIDTH`, `AVERAGE-BANDWIDTH`, `RESOLUTION`, `CODECS`, `FRAME-RATE`), lowest variant first so players start there |
| `GET /api/events/{eid}/hls/{rendition}/index.m3u8` | VOD media playlist, built from the metadata (no round trip to the edge) |
| `GET /api/events/{eid}/hls/{rendition}/init.mp4`, `…/segNNNNN.m4s` | fetched from the edge on first request, then served from the cache; HTTP ranges supported |
| `GET /api/events/{eid}/clip` | the progressive MP4. On a cold cache, a request from the start (`Range: bytes=0-` or none) streams the bytes as they arrive, with up to `clip_inflight` chunk requests in flight; after that, ranges are served from the cache |
| `GET /api/events/{eid}/clip/frames` | frame times and keyframes of the MP4, for frame stepping |

### Cache and prefetch (console config, `[console]`)

| Key | Default | |
|---|---|---|
| `clip_cache_dir` | `$CVKIT_CLIP_CACHE_DIR` or `<tmp>/cvkit-clip-cache` | must be writable; the k8s manifests mount an emptyDir at `/cache` |
| `clip_cache_mb` | 2000 (`$CVKIT_CLIP_CACHE_MB` overrides) | least recently used files go first; two requests for one file share one fetch |
| `clip_inflight` | 4 | chunk requests in flight per file |
| `prefetch` | true | when an event alerts or is verified real (live, not the replay at start), fetch its lowest rendition into the cache in the background: at most 2 events at a time, one file at a time. While the clip is still being recorded, ask again every 20 s for up to 5 minutes |
| `prefetch_min_kbps` | 200 | stop prefetching an event whose segments arrive slower than this |

Measured with a fake edge in `components/verify/tests/test_clips.py` (the per-request delay and bandwidth stand
in for the leaf link; 1.3 MB MP4, 60 kB sub segments):

| Link | First HLS segment playable | Whole MP4 fetched before the first byte (the old way) |
|---|---|---|
| 300 ms per request, 4 Mbit/s | 1.0 s | 3.8 s |
| 150 ms per request, 20 Mbit/s | 0.5 s | 1.1 s |

The gap grows with clip length: the old way grows with the clip, while HLS needs only one segment to start.

## Browser player (console page)

- Opening a clip asks `hls` first. Native HLS (Safari, iOS, and Chromium builds that have it) gets
  `master.m3u8` as the `<video>` source. Other browsers get the vendored **hls.js 1.7.5** (light build,
  `cvkit_verify/static/`, Apache-2.0), loaded the first time a clip plays. The page loads nothing from a CDN.
- Playback starts on the lowest rendition, and adaptive bitrate (ABR) steps up. The **quality** menu offers
  Auto (showing the current level), then each rendition (for example 360p and "1440p (full)"). hls.js switches
  level; native HLS switches to that rendition's playlist at the same moment.
- The detection marker uses the playlists' program date-time (`hls.playingDate` / `getStartDate()`).
- **Frame stepping and zoom** need the MP4's frame table. The first step, jog or zoom switches the player to the
  MP4 at the same wall-clock moment. Older edges, or a fatal HLS error, play the MP4 as before.

## Viewer app (cvkitio/viewer): change needed

`video_player` plays HLS natively: AVPlayer on iOS and macOS, ExoPlayer on Android. In
`lib/screens/clip_player.dart`:

1. `GET api/events/<id>/hls` with the same auth headers. On 200, play
   `VideoPlayerController.networkUrl(Uri.parse('<base>api/events/<id>/hls/master.m3u8'), formatHint:
   VideoFormat.hls, httpHeaders: <the same basic-auth headers>)`. On 404 (`X-Clip-Fallback: clip`), keep
   today's `clipUrl(eid)`.
2. The headers have to reach every playlist and segment request. ExoPlayer passes `httpHeaders` to its HTTP data
   source for all requests. AVPlayer gets them through `AVURLAssetHTTPHeaderFieldsKey`, which `video_player`
   sets. Cookie (OIDC) consoles rely on the platform cookie store, as for the MP4 today.
3. Optional: a quality menu from the `renditions` list. `video_player` has no level API, so play
   `renditions[i].playlist` instead of the master to force a level.
4. Keep the MP4 (`clip`) for download and for frame-accurate scrubbing, if the app adds it.
