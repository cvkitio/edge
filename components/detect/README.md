# detect — on-device detection on a Hailo

Runs a tiered pipeline on a Raspberry Pi 5 with a Hailo AI HAT: a near-free
motion check on every camera's compressed stream, YOLO on the Hailo only where
something moves, and events (with snapshots) on NATS JetStream for heavier
processing downstream.

## Tiers: cheap first, expensive only when it's worth it

| Tier | Where | What | Cost per camera | Runs |
|------|-------|------|-----------------|------|
| 0 | edge, CPU | cvkit emd inspector + quiet-floor rule on encoded frame sizes (no decode) | µs per frame | always, every camera |
| 1 | edge, Hailo | decode, YOLO, tracker, "has it moved" filter, snapshot | ~17 ms Hailo + decode per frame | only while the Tier 0 gate is open |
| 2 | nas01 / cloud | vision model on snapshots or clips (describe, verify, classify) | seconds and cents per event | only on Tier 1 events, batched |

**Tier 0** (`motion.py`) reuses `components/emd/src/emd_inspector.c` unchanged,
built as `libemd_inspector.so` and called through ctypes. A static scene from a
modern encoder is a stream of tiny P-frames (40–100 bytes on an Axis
sub-stream with Zipstream), and movement makes them jump. Two signals open the
gate: the inspector's burst detector (z-score against its running mean), and a
quiet-floor rule (P-frame > 2× the scene's quiet floor and > floor + 100 B).
The floor is needed because the inspector's mean and variance soak up
sustained motion within a second or two, and a busy scene never looks unusual
to it. The gate stays open while either signal continues and while Tier 1 is
tracking something that moves, closes `hold_s` after that, and never stays
open longer than `max_open_s`. For the floor rule "continues" means a run of
`on_threshold` frames, the same evidence that opens the gate: Axis streams
carry a P-frame after every keyframe that is several times the quiet floor,
and when one such frame was enough, a gate that opened once stayed open until
`max_open_s` on quiet indoor scenes.

The floor follows the *smallest* quiet frames, which suits a clean scene. A
dark or noisy scene has quiet frames spread over 2–5×, for example 70–800 B
from sensor noise in a dim hall, so the minimum sits far below a typical quiet
frame and the gate never closes. `floor_quantile = 0.5` makes the floor track
the median quiet frame instead; it settles over the first 50 P-frames, and
after `max_open_s` it restarts from the recent median rather than from zero.
In replays of 14 cameras' 15-minute recordings (Dec 2026), it closed the gate
on two noisy indoor cameras (0.74 and 1.0 duty to 0.0 and 0.18). On the quiet
cameras, 5-second injected bursts of +300 B a frame were all still caught.
Don't use it on cameras that look at trees or grass in wind: there it lifts
the floor to the wind's level and misses people (use `mv_confirm_blob`).

**Tier 1** (`pipeline.py`) is a second GStreamer pipeline fed through an
`appsrc`. When the gate opens, the encoded frames since the last keyframe are
replayed so decoding starts at once (ask the camera for a 1 s keyframe
interval). A closed gate costs no decode and no Hailo time. Events need a
track that has *moved* (`min_move`), so a fire extinguisher or a parked
forklift that YOLO mislabels never becomes an event.

**Tier 2** is `components/verify` on nas01: it reads `DETECT` start events and
their snapshots, merges cameras that overlap, asks a vision model whether each
detection is real, publishes `events.verified.<site>.<camera>` and raises
alerts. Only events that pass Tier 1 reach it, so cost scales with activity,
not with camera count. See its README.

### Tuning Tier 0

1. Run with `[gate] mode = "shadow"` and `trace_dir` set. Tier 1 then sees every
   frame (ground truth), and Tier 0 logs one CSV row per encoded frame.
2. Export the run's `events.detect` messages to JSON.
3. `PYTHONPATH=. python tools/gate_replay.py --traces <dir> --events events.json
   --grid floor_ratio=1.5,2,3 floor_min_bytes=50,100,200`
   reports recall (moving objects the gate would have passed to Tier 1), duty
   (share of camera-time the Hailo runs) and opens per hour for each setting.
   Override per camera with `gate = { ... }` in its `[[camera]]` block.

### Gate performance in production

`tools/gate_stats.py` needs no traces or shadow run: it reads the gate's own `events.motion` and Tier 1's
`events.detect` from the hub and reports, per camera and per day, duty (share of camera-time the Hailo runs),
opens per hour, open durations, opens forced shut by `max_open_s` (a scene that never goes quiet: trees, rain),
the share opened by the quiet floor vs the z-score, yield (share of opens that produced an event) and, for
cameras in shadow mode, true misses.

```sh
PYTHONPATH=. python tools/gate_stats.py --nats nats://<hub>:4222 --days 7 --json gate.json
```

High duty with low yield is the signal to tune: the Hailo is busy on motion that never becomes an event.

```
camera ──RTSP sub-stream──▶ cvkit-edge-01 (Pi 5 + Hailo-8L)
                              decode → YOLOv8s on Hailo → hailotracker → EventTracker
                              │
                              ▼ nats://127.0.0.1:4222
                            nats-server (leaf node, JetStream domain edge01)
                              stream EDGE_DETECT: events.detect.>, snapshots.>
                              │ leaf link, outbound only
                              ▼ <hub>:7422
                            NATS hub on nas01 k3s (namespace cvkit, domain hub)
                              stream DETECT  ◀── sources EDGE_DETECT from each edge
                              │
                              ▼ durable consumers (examples/consume.py)
```

**Why a leaf node with its own JetStream domain.** The edge box only dials
out, so it works behind NAT or a firewall. Events are written to disk on the
box first. When the link to the hub drops, nothing is lost: the hub's `DETECT`
stream sources `EDGE_DETECT` and catches up when the link returns. Live
subscribers on the hub still see each event the moment it is published.

## Events

`events.detect.<site>.<camera>`, JSON, schema `cvkit.detect.v1`:

```json
{
  "schema": "cvkit.detect.v1", "event_id": "4f0c…", "kind": "start",
  "site": "home", "camera": "driveway", "edge": "cvkit-edge-01", "model": "yolov8s_h8l",
  "ts": "2026-11-24T01:02:30.274+00:00", "first_seen": "…", "last_seen": "…", "duration_s": 0.4,
  "track_id": 1, "label": "person", "confidence": 0.89, "max_confidence": 0.89,
  "bbox": [0.41, 0.22, 0.52, 0.71], "frames": 5,
  "snapshot": {"subject": "snapshots.home.driveway.4f0c…", "bytes": 61234}
}
```

- `start` is sent once a track of a label in `events.labels` has persisted for
  `min_frames` frames above `min_confidence`; it carries a JPEG snapshot with
  the box drawn, on its own subject `snapshots.<site>.<camera>.<event_id>`.
- `end` is sent when that track has been unseen for `lost_after_s`, with the
  duration and best confidence. Start and end share `event_id`.
- `bbox` is normalised `[x0, y0, x1, y1]` on the original frame.
- Every message carries `Nats-Msg-Id`, so retries never duplicate.

`events.motion.<site>.<camera>` (schema `cvkit.motion.v1`) records each Tier 0
gate `open`/`close`, with the z-score, floor and open duration. These are
useful on their own, for example to cut clips without running any model.

`edge.status.<site>.<edge>` (not stored) is a heartbeat every 30 s with
per-camera Tier 0 fps, Tier 1 fps, gate state and duty, frame and event
counts, restarts and the last error.

**What counts as a detection** is `[events] labels` and `min_confidence`, unless NATS KV `cvkit_labels` on the
box's own server says otherwise: key `<site>` for every camera of a site, `<site>.<camera>` for one camera (it
wins), each `{"labels": [...], "min_confidence": 0.5}`. Changes apply live, without a restart (`labels.py`), and the
heartbeat reports each camera's `labels`, `min_confidence` and `labels_from` (camera, site or config).
cvkit-console's Admin tab edits them from the hub through the box's JetStream domain; the box keeps working from its
local copy while the link is down. See docs/deployment/adding-a-site.md, section 15.

`edge.thumb.<site>.<camera>` (request/reply, not stored) answers with a JPEG of that camera's latest keyframe
(payload: width in px, default 640), decoded in software only when asked: ~50 ms for a 720p keyframe on the Pi 5.
The reply has `Cvkit-Ts` (when the keyframe arrived) or, with an empty body, `Cvkit-Error`. cvkit-console's
Cameras tab uses it.

Event clips (`clips.py`, `[clips]`) stay on the box. A camera with a `main_url` records its sub-stream and its
full-resolution main stream side by side. Each clip is written as a progressive MP4 and as HLS (fragmented MP4
segments of about 1 s per rendition, `hls.py`, no re-encoding). `edge.clips` lists them, and `edge.clip` serves
any file of them in 512 KB chunks. The console plays the clip from the sub-stream first and steps up to the main
stream as the link allows. See docs/api/clip-hls.md for the file layout, the API, and the disk and bandwidth cost.

Battery cameras that sleep (Reolink Argus and similar, `mode = "wake"`) are opened only for a few seconds
at a time: on a schedule (every 10 minutes by default), on the camera's own motion alert over MQTT, or on
request (`edge.wake.<site>.<camera>`). They are reached through a separately run bridge (Neolink), and
their heartbeat state is `asleep`, `waking`, `awake` or `unreachable`. See
[INSTALL.md, "Battery and solar cameras"](INSTALL.md#battery-and-solar-cameras).

## Install on an edge box

For every platform (Pi, Linux Docker, Kubernetes, macOS, Windows) and for camera discovery, see
[INSTALL.md](INSTALL.md). This section is the Pi detail.


Prerequisites (already done on cvkit-edge-01): Raspberry Pi OS trixie,
`hailo-all`, kernel held at 6.12 (the Hailo dropped off PCIe on 6.18), and
`nats-server` configured as a leaf node of the hub. The leaf config is
`/etc/nats-server.conf` (root:nats 0640, it holds the leaf password from the
`nats-credentials` Secret in namespace `cvkit`):

```
server_name: cvkit-edge-01
listen: 127.0.0.1:4222
jetstream { domain: edge01, store_dir: /var/lib/nats-server, max_file_store: 8GB }
leafnodes { remotes = [ { urls: ["nats-leaf://leaf:<password>@<hub>:7422"] } ] }
```

Then, from the repo:

```sh
components/detect/deploy/sync.sh pi@<edge>   # detect + the emd inspector source
ssh pi@<edge> 'sudo bash cvkit-detect/deploy/install.sh'
```

This creates the `cvkit` user, a venv at `/opt/cvkit/venv` (using the OS
GStreamer, Hailo and OpenCV bindings), a sample clip, `/etc/cvkit/detect.toml`
from `config.example.toml` (only if absent: it holds camera credentials), and
the `cvkit-detect` systemd unit. Logs: `journalctl -u cvkit-detect -f`.

Once per new edge box, add its domain to the hub stream:

```sh
NATS_URL=nats://127.0.0.1:4222 bash deploy/hub-streams.sh edge01 [edge02 …]
```

## Throughput

Measured on cvkit-edge-01 against Axis camera sub-streams at a customer site (26 Nov 2026):

- Hailo-8L, YOLOv8s 640×640: about 59 fps on the chip. Running YOLO on every
  frame, that is about 5 cameras at 10 fps.
- Gated (this design): Tier 0 handled 80 streams on one Pi, peaking at 800
  frames/s, with about 10% CPU and about 1 GB RSS (the shared Tier 1 pool keeps
  memory flat). The cameras ran out first: each Axis serves about 110–120
  frames/s across all its sessions.
- The edge ceiling is therefore the Hailo's share of active time: about
  59 / (10 fps × average gate duty). That is about 35 cameras at 17% duty (a
  hall with a worker active) and over 100 at 5%. Bursts beyond `slots`
  simultaneously active cameras queue and rotate every `slot_max_s`.
- Prefer H.265 sub-streams when Tier 1 decode load matters (hardware decode on
  the Pi 5); Tier 0 doesn't decode at all.

## Tests

```sh
cd components/detect && python -m pytest
```

`tests/` covers the event state machine (including the movement filter), the
letterbox maths and the Tier 0 gate. The gate tests compile the real
`emd_inspector.c` with gcc. The pipeline itself is tested on the box against
the sample clip and live cameras.

## Detector backends (Pi, Mac, PC, Linux, NAS)

Tier 1 is pluggable (`cvkit_detect/detectors/`), so cvkit runs on hardware people already have:

| `[model] backend` | Runs on | Notes |
|---|---|---|
| `hailo` (default) | Raspberry Pi 5 + AI HAT (Hailo-8L/8) | `hailonet` + `hailotracker` inside GStreamer; `hef = …` |
| `onnx` | anything with ONNX Runtime: Mac (CoreML), NVIDIA (CUDA/TensorRT), Windows GPUs (DirectML), Intel (OpenVINO), any CPU | `onnx_model = "yolox_tiny.onnx"`, `onnx_format = "yolox" \| "yolov8"`, `onnx_providers = ["auto"]`; boxes get track ids from `tracker.IoUTracker` |

How fast is my machine? `python -m cvkit_detect.bench --model yolox_tiny.onnx` (needs only numpy, opencv and onnxruntime) prints fps and how many cameras that supports at 17% and 50% gate duty. Measured on nas01 (Xeon Silver 4208, CPU only, FP32): YOLOX-s 640 8.5 fps, YOLOX-tiny 416 28.9 fps, YOLOX-nano 416 50.4 fps.

Linux trial in Docker (no Hailo; Tier 0 + ONNX Runtime + a local NATS JetStream server in one container):

```sh
docker build -f detect/docker/Dockerfile -t cvkit-detect components/
docker run -d --name cvkit -v ./cvkit:/config -v cvkit-data:/data -p 4222:4222 cvkit-detect
```

`tools/hailo_switch.py` measures the Hailo model-switch cost. On the Hailo-8L (Pi 5, HailoRT 4.23, 7 Dec 2026): switching back to the detector costs about 5.3 ms and to a second model 1.2–3.2 ms; running a second model once every 5 detector frames costs 7–14% of detector throughput, once every 25 frames 1–7%.

### Outdoor scenes (trees in wind)

Frame sizes alone can't tell trees from people: on two outdoor home cameras (69-minute shadow run, 8 moving objects) keeping every object leaves the gate open 81–96% of the time whatever the thresholds. `[gate] relearn_idle_s = 10` closes the gate when it has been open that long with no moving Tier 1 track and raises the quiet floor to the busy level: in replay, duty fell from 96% to 62% with all 8 objects still caught, and the indoor run was unchanged (98.1% recall, 17% duty). It is off by default until it has more outdoor data behind it.

`[gate] mv_confirm_blob` uses the motion vectors (next section) instead. The gate still opens on frame sizes and the probe decodes while it is open, but Tier 1 gets frames only once the largest travelling blob reaches that many grid cells, and for `mv_confirm_hold_s` (4 s) after the last one or while Tier 1 tracks a moving object. On two fence-line cameras with grass and shrubs in the wind (15-minute recordings, 720p, Dec 2026), the gate was open 73% and 88% of the time. A travelling blob of 8 cells or more was seen within the last 4 s for at most 3% and 10% of that time. People on the indoor and yard cameras at the same site had episode blobs of 36 to 130 cells. Tier 1 starts about 2 s after the gate opens, because the 4-second window has to fill first, and a small, distant person can stay under the threshold. Turn it on per camera, for scenes that sway (`[gate.camera.<name>]`), not for indoor scenes, where reflections and lighting travel too.

### Travel or sway: motion vectors (shadow)

The encoder has already worked out where every block moved, and that tells swaying from travelling. Over a few seconds, leaves, IR noise and insects go back and forth, so their motion vectors cancel out. A person or a car keeps going one way, so theirs add up. The probe decodes the sub-stream only while the gate is open, in C: `libemd_mvprobe.so` (`components/emd/src/emd_mvprobe.c` and `emd_mvgrid.c`), loaded through ctypes by `motionvectors.py` the way the Tier 0 inspector is. It runs libavcodec (linked dynamically, `+export_mvs`, one thread, no loop filter) on its own worker thread. Per cell of a 32-column grid it computes **efficiency = |Σ vectors| ÷ Σ |vector|** over 4 s, removing the camera's own shake (the median vector) first. Active cells are then classed as:

- **travel:** 4-second efficiency ≥ 0.6
- **sway:** each 0.5 s chunk is coherent but the 4 s window cancels out
- **jitter:** neither

On the 6 Dec home clips (one night and morning, two cameras), the 10 real people had a best box efficiency of 0.47–0.97, and 9 of them scored 0.74 or more. None of the 46 night re-detections of parked cars (IR noise and insects) scored above 0.28. That is one site and a small sample, so treat it as a lead, not a threshold.

It changes no decision yet. Where its scores appear:

- **Event start** carries `mv` (`active` cells, `travel` share, median `eff`, `sway` share) for the box as it qualified.
- **Event end** carries the best score over the event's life.
- **Each gate close** (`events.motion`) carries an episode summary: largest travel blob, mean sway and jitter cells.
- **The heartbeat** carries `mv.sway_frac`: the share of the frame that keeps swaying. This is a learned scene feature for the context bandits.

Replay saved clips with `tools/mv_replay.py` (it also draws overlays); `tools/mv_stats.py` reports the production scores from the hub (events by label against a candidate line, gate episodes with no event that a motion-vector vote could have closed). Both use `MVField`, the numpy version of the same scoring, which `tests/test_mvprobe_parity.py` holds the C code to. Settings are under `[mv]`, and `enabled = false` turns it off.

**Codecs.** H.264 always. H.265 needs a libavcodec with cvkit's HEVC motion-vector export patch: `ffmpeg/` builds one (FFmpeg 7.1.5 plus `ffmpeg/patches/`, LGPL-2.1, decoders only), `ffmpeg/Dockerfile` builds it with the probe for any architecture as a tarball for `/opt/cvkit`, and the Linux container image (`docker/Dockerfile`) ships the same build, from the same two scripts (`ffmpeg/build.sh`, `ffmpeg/build-mvprobe.sh`). With it, the probe decodes H.265 with `mvs_only`, which parses the stream but skips all pixel reconstruction (same vectors, a fraction of the work). A stock libavcodec exports no HEVC vectors, so H.265 cameras then get no scores and a warning, and H.264 cameras are unaffected. `codec = "auto"` on a camera asks it at startup (RTSP DESCRIBE) which codec it sends.

- **Block sizes.** H.264 gives a vector per block of 16x16 or smaller. An H.265 prediction unit can be up to 64x64 (or an asymmetric shape such as 32x8), which is wider than a grid cell on a sub-stream. So blocks larger than 16x16 are split into 16x16 tiles, each with the block's vector and its share of the area (`emd_mv_tile`, `tile_blocks`). A car coded as one 64x64 unit then marks the cells it covers, as its 16 macroblocks would in H.264.
- **Agreement with H.264**, the same scene encoded both ways and run through the probe (`tools/mv_codec_compare.py`): per-second travel cells correlate at r = 0.999 (CDnet `fall`) and 0.996 (`highway`), with means within 2–5%. H.265 marks fewer cells active and jitter, because its large merged blocks carry less noise. On real cameras (Axis, `videocodec=h265`) the vectors arrive as expected: 32x32 coding trees, P-frames only. The scenes captured so far were static, at night, so they don't test a moving object yet. There the H.264 encoder produced 145 travel cells a second of noise vectors on one camera and H.265 6. Recheck the thresholds (`active_frac`, sway) on daytime H.265 footage before trusting sway maps there.
- **Libraries on the Pi.** The patched libraries are named `libavcodec_cvkit.so.61` / `libavutil_cvkit.so.59` and live in `/opt/cvkit/ffmpeg/lib`. `libemd_mvprobe.so` finds them through an rpath. Debian's FFmpeg (`libavcodec.so.61`, needed by Hailo's software, gst-libav and python3-av) stays installed and untouched. The suffix matters: the dynamic loader satisfies a dependency with any already-loaded library of the same soname, so an unsuffixed copy would end up serving the whole process, or none of it. `deploy/install.sh` links the probe to `/opt/cvkit/ffmpeg` when it is there and to the system libavcodec otherwise. The log says which: `motion vectors: … (libavcodec 61.19.101, LGPL version 2.1 or later); H.265: yes`.
- **Licence.** The cvkit build is LGPL-2.1-or-later (`build.sh` stops unless configure and `config.h` say so). The detector process still loads Debian's GPL libavcodec through gst-libav and python3-av; that is a separate fix.
- Without `libemd_mvprobe.so` (`/opt/cvkit/lib`, or `CVKIT_EMD_MVPROBE`), every camera runs without scores. If a candidate library exists but won't load (say its libavcodec was removed), the next candidate is tried.

**Threads.** `feed()` copies the access unit into a preallocated byte ring and posts a semaphore: no lock, no allocation, 1–7 µs median on the Pi. Decoding inside `feed()` instead would hold the ingest thread for the whole decode (p99 up to 17 ms at 1080p), so the worker thread stays. Classes reach `score_box` through a lock-free triple buffer, recomputed every 0.2 s of stream time; episodes through a seqlock.

**Cost**, decode plus scoring, per frame of the sub-stream while the gate is open. Clip: one outdoor camera clip at 15 fps, P-frames only. Grid: 32 columns, 4 s window. Measured with `components/emd/tests/bench_mvprobe.c` and the previous PyAV probe on the same clips.

| | Pi 5, H.264 (stock libavcodec 7.1.5) | | | nas01, H.264 | | | nas01, H.265 (patched 7.1.5) | | |
|---|---|---|---|---|---|---|---|---|---|
| | 640x360 | 1280x720 | 1920x1080 | 640x360 | 1280x720 | 1920x1080 | 640x360 | 1280x720 | 1920x1080 |
| Python probe, ms/frame | 1.81 | 5.13 | 10.87 | 1.86 | 4.82 | 9.76 | 1.55 | 3.61 | 6.02 |
| C probe, ms/frame | **0.80** | **3.14** | **6.81** | **0.84** | **2.97** | **5.97** | **0.89** | **2.68** | **5.04** |
| of which libavcodec alone | 0.78 | 3.05 | 6.54 | 0.90 | 2.65 | 5.73 | 0.83 | 2.61 | 4.93 |
| `MVField.add` (Python), ms | 0.36 | 0.62 | 1.05 | 0.43 | 0.81 | 1.34 | 0.36 | 0.56 | 0.66 |
| `emd_mvgrid_add` (C), ms | 0.020 | 0.063 | 0.134 | 0.026 | 0.086 | 0.179 | 0.018 | 0.048 | 0.059 |
| `score_box`: Python / C | 0.46 ms / 1.1 µs | 0.47 ms / 1.7 µs | 0.46 ms / 1.7 µs | 0.68 ms / 0.9 µs | 0.99 ms / 1.1 µs | 0.62 ms / 1.2 µs | 0.69 ms / 0.6 µs | 0.56 ms / 1.4 µs | 0.65 ms / 1.1 µs |
| Memory added per camera: Python / C | 20 / 2.2 MB | 73 / 3.3 MB | 161 / 4.8 MB | 43 / 9 MB | 143 / 13 MB | 307 / 20 MB | 41 / 10 MB | 139 / 19 MB | 294 / 33 MB |

**H.265 on the Pi 5** (cvkit's LGPL libavcodec 7.1.5 with NEON, `components/detect/ffmpeg/Dockerfile`; 8 Dec 2026; one thread, with the detector service running). Clips: a VIRAT surveillance scene encoded with x265, P only, plus the same scene in H.264 for comparison, and two real Axis sub-streams, each recorded in both codecs at the same time. Tool: `bench_mvprobe`, and a libavcodec-only decode loop for the three decode modes.

| ms/frame | VIRAT 640x360 | VIRAT 1280x720 | VIRAT 1920x1080 | Axis 1024x768 | Axis 1280x720 |
|---|---|---|---|---|---|
| probe, H.264 (decode + scoring) | 0.46 | 2.19 | 6.89 | 1.64 | 2.88 |
| **probe, H.265** (`mvs_only` + scoring) | **0.18** | **1.08** | **4.01** | **0.61** | **0.73** |
| libavcodec H.265: full decode | 0.82 | 4.12 | 13.94 | 3.00 | 5.76 |
| libavcodec H.265: no loop filter | 0.79 | 3.57 | 11.65 | 2.52 | 5.31 |
| libavcodec H.265: `mvs_only` | 0.16 | 1.00 | 3.87 | 0.49 | 0.60 |

`mvs_only` costs 3.6–9.6x less than a full H.265 decode here, and an H.265 camera costs the probe less than the same scene in H.264. The exported vectors are byte-identical, on arm64 and x86-64, to those from a full decode by the patched FFmpeg master build. That holds on 10 clips: three real Axis streams, CDnet, VIRAT with B-frames, and 4 slices with WPP.


Classes cost 0.04–0.06 ms per recompute, and summary 3–5 µs. nas01 ran at load average 8–9, so its numbers carry roughly ±15% noise. Memory is the resident-set growth of a fresh process, so it includes the decoder and the queue (2 MiB at most). On the Pi the C probe still costs one software decode per frame, reported as `mv.ms_per_frame` in the heartbeat.
