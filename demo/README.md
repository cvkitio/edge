# cvkit public demo

A read-only cvkit that anyone can open from cvkit.net. It shows real detections on a wall of
synthetic cameras: public, licence-safe recordings replayed as RTSP streams.

```
 recordings (CC BY / PD)        stream server              edge box                    cvkit+ cloud (demo)
 build_feeds.py ──────────▶ mediamtx, loops each ──▶ cvkit-detect (Pi 5 + Hailo) ──leaf──▶ NATS hub ──▶ console, read-only
 640x360, 10 fps, H.264     file as rtsp://…/<name>   gate, YOLO, events, clips   (dials out)               demo login on cvkit.net
```

Until the demo box and the cloud exist, the same thing runs on one k3s node (`k8s.yaml`, `deploy.sh`): the
detector on CPU, its own NATS, and the console in role `viewer`, in a namespace of its own so demo events never
mix with a real site's.

## Build the feeds

```sh
python3 -I demo/build_feeds.py --csv <datasets>/demo-feeds.csv --out <demo> -n 40 --cap caviar=2
PYTHONPATH=components/detect uv run --with onnxruntime --with opencv-python-headless --with numpy \
    python demo/calibrate_gate.py --demo <demo> --model yolox_tiny.onnx -j 4     # per-feed gate, see below
python3 -I demo/make_configs.py --demo <demo> --host <stream-host> -n 40   # --shards, --detect-fps, --keep-hours: see below
DEMO=<demo> docker compose -f demo/compose.yml up -d
demo/deploy.sh <demo>                     # optional: detector + NATS + read-only console on k3s (namespace cvkit-demo)
```

- **What it keeps:** only footage that may be shown publicly and used commercially, recorded from static cameras:
  CC BY 4.0, CC BY-SA, and the Public Domain Mark.
- **What it drops:** anything NC or ND, anything "research only", and VIRAT (internal only).
- **Encoding:** each feed is re-encoded as a camera sub-stream: H.264, 640x360, 10 fps, 1 s GOP, no B-frames.
- **Credits:** `ATTRIBUTION.md` lists the credits the demo page must show.
- **Current build (40 feeds, 2 GB):**
  - 28 MEVA (school, bus station, hospital, admin; some thermal)
  - 2 CAVIAR lobby (capped: one-minute loops of low-resolution MPEG-1, busy and grainy, so the gate never closes)
  - 4 hour-long building-site CCTV recordings
  - 4 hour-long Montréal street-corner recordings
  - 2 Vancouver intersection recordings
- **Server cost:** serving all 40 takes about 11% of one nas01 core, because mediamtx loops with `-c copy` and doesn't re-encode.

## Motion gate on the demo feeds

**With cvkit-detect's default gate, the gate was open 88% of the time (median 95%); calibrated per feed it is
open 35% (median 23%), and it still lets through 510 of the 532 events YOLO finds (default: 515).** Measured
offline over 10 minutes of every feed, with YOLOX-tiny as ground truth (`calibrate_gate.py`).

- **Why it stayed open: encoding grain, not activity.** Six feeds have no people or vehicles in them at all
  (empty porches, a night stairwell, a thermal car park) and still held the gate open 93-98% of the time.
  The feeds are re-encodes of grainy, often upscaled recordings. With nothing moving, their P-frames swing 2-3x
  from frame to frame (about 150-600 B at 640x360), and the duplicate frames that the frame-rate conversion
  inserts are only 35-60 B, which drags the quiet floor down. The default floor rule (2x the floor *and* 100 B
  above it) was tuned on Axis sub-streams, whose quiet P-frames are small and steady, so it reads this grain as
  motion.
- **Not the loop seams:** 7 of 358 gate openings on the short (5-minute and 1-minute) loops happen at a seam.
- **Partly busy footage, by design:** the Vancouver intersection, the night street corners (snow, headlights)
  and a few MEVA school scenes really are busy most of the time.
- **What didn't work:** a single bigger margin for every feed (800 B: duty 38% but only 86% of events, because
  small figures in low-resolution feeds add only a few hundred bytes), margins scaled from each feed's own
  frame-size percentiles (busy feeds inflate them).
- **Helps a little, not done yet:** temporal denoising at encode time (`hqdn3d` after scaling). On 20 of the
  feeds it takes the calibrated duty from 27% to 24% and the events let through from 94% to 96%. Worth folding
  into `build_feeds.py` at the next full rebuild (then calibrate again).
- **What works: a per-feed gate.** Each feed loops the same footage forever, so `calibrate_gate.py` tunes its
  gate on exactly what it will replay, the way an install-time calibration would tune a real camera:
  `floor_ratio = 1.5`, `floor_min_bytes` 200-2000 B, and for feeds busy with things YOLO ignores (snow, a
  crowded lobby) `relearn_idle_s = 10`. It writes them into `feeds.json`; `make_configs.py` turns them into
  per-camera `gate = {...}` overrides.

Still open most of the time: the 2 CAVIAR lobbies, the Montréal street corners at night and the Vancouver
intersection (there's always a car moving), and the three busiest MEVA school scenes.

## How many cameras the CPU detector carries

The k3s detector checks frames on CPU, and the model is the limit. YOLOX-tiny at 416x416 takes 210 ms a frame on
one thread of nas01's Xeon Silver 4208, and 113 ms on four threads. A model's `run()` is one at a time, and one
thread gives the most frames per core (210 core-ms a frame, against ~450 on four threads). So the demo runs
**several detectors**, each with its own model on one thread: `make_configs.py --shards N` (default 4) splits the
cameras round robin into `detect-<i>.toml`, edge `demo-k3s-<i>`. `k8s.yaml` runs them as a StatefulSet, each with
2 cores and its own volume.

The motion gate costs almost nothing per camera: 400 frames a second from 40 cameras are read and gated on well
under a core. What limits the demo is how many gates are open at once, because each open camera holds a slot (9 to
14 of 40 on these feeds, about 22 of 80), and how many frames a second each open camera asks the model for.
Measured on nas01, with other load (load average 13-25 on 16 threads):

| Detectors | Rate per camera | Cameras | Frames checked a second | Result |
|---|---|---|---|---|
| 1 (4 threads, 4 cores) | 10 fps | 40 | 11 | ~100 wanted. Backlog 13-20 s, ~700 frames skipped in 3 minutes |
| 1 (4 threads, 5 cores) | 2 fps | 40 | 10-11 | Kept up while few gates were open. Busy loops went back to backlog 20 s+, frames skipped, slow clip and live-frame answers |
| 1 (4 threads, 5 cores) | 1 fps | 80 | 11 | 40-50 cameras waited 50-60 s for a slot, ~170 frames/s skipped. Doesn't fit |
| **4 (1 thread, 2 cores each)** | **2 fps** | **40** | **19-20.5 (~5 a detector)** | **Nothing skipped, backlogs 0-7 s that clear. 5.2 cores in all (1.3 a detector), host load down** |

Each detector's model runs flat out at ~5 frames a second, so a higher rate per camera, or more cameras, needs
more detectors (each ~1.3 cores). `--detect-fps` sets the rate for the CPU detectors only. The Pi config keeps 10,
because Hailo checks a frame in a few milliseconds. Health → "Edge performance" shows the live numbers, one row
per detector.

The detectors share site "demo", so each stays quiet about cameras it doesn't have (thumbs, clips, debug). NATS
takes the first answer, and a box answering "unknown camera" would hide the real one. That fix is
`fix/edge-shared-site`, needed before the demo runs more than one detector.

## What the demo keeps, and for how long

`--keep-hours` (default 1) sets all of these:

| What | Where | Kept |
|---|---|---|
| Events, snapshots, clip notices | NATS stream `EDGE_DETECT` (`stream_max_age_days`) | 1 h (and at most 2 GB) |
| Clips (MP4) | each detector's volume (`[clips] max_age_s`, `max_total_mb` 1500 each) | 1 h |
| Event list, analytics | the console's memory (`keep_events_h`) | 1 h, so the analytics show the last hour |
| Cameras listed | the console (`forget_cameras_after_h`) | dropped 1 h after their last heartbeat or event, so a past layout's cameras go |

The console's settings KV buckets (names, rules, last-seen) hold no footage.

## Zoom on the demo

A viewer console usually has no zoom, because super-resolving people for anyone with a viewer login is a privacy
question on a real site. The demo's footage is public research recordings, so `console.toml` sets
`viewer_zoom = true`:

- "Zoom into the box" super-resolves the event snapshot's detection box. It is a GET, done on the server and
  cached.
- "Zoom a region" in the clip player works for a viewer without uploading anything. The page sends
  `GET /api/events/<id>/clip/zoom?t=<s>&box=x0,y0,x1,y1`, the edge box holding the clip decodes that frame
  (`edge.frame`), and the console super-resolves the region. The box is grown to at least 6% of the frame, and
  results are cached.
- At most `superres_at_once` (2) super-resolutions run at a time. Others get 429 "busy, try again", and one
  that outlasts 30 s gets 504. The traefik limits still apply.
- Both views keep the caption that super-resolution fills in plausible detail.
## Camera names

Each feed gets a short name and a one-line description from the vision model (cvkit-console's describe feature,
KV `cvkit_cameras`): one call per feed from its live still, about $0.0002 each with `xiaomi/mimo-v2.6-flash`.
The demo's console is read-only to visitors, so the names are written once by the owner (the bulk "Name unnamed
cameras" on an owner console pointed at the demo's NATS, or a one-off script using `cvkit_verify.describe`).
`console.toml` also sets `auto_describe` for feeds added later; it only acts when the console has a key
(secret `cvkit-demo-describe`, field `OPENROUTER_API_KEY`) and HTTPS egress, which `public.yaml` doesn't
allow today.

## Public access

The demo runs on nas01 (k3s, namespace `cvkit-demo`) and is public at `https://<host>/cvkit-demo/` through a
Tailscale Funnel path into traefik:

    demo/deploy.sh /srv/data/cvkit/demo                     # images, ConfigMaps, k8s.yaml and public.yaml
    sudo tailscale funnel --bg --set-path /cvkit-demo http://127.0.0.1:80/cvkit-demo

Funnel keeps the path across tailscaled restarts. To take the demo offline:
`sudo tailscale funnel --set-path /cvkit-demo off` (the console stays up inside the cluster).

What stands between the internet and the demo (`demo/public.yaml`, tested through the public relay):

| Layer | Guard | Checked |
|---|---|---|
| Console | `role = "viewer"`: every write is a 403; zoom (super-resolution) and the push-device list are 403 too | POST/PUT/DELETE refused; `/api/devices`, `/api/snapshot/*/zoom` 403 |
| traefik | Only `GET`/`HEAD` under `/cvkit-demo/`, never `/cvkit-demo/app`; anything else is traefik's 404 and never reaches the pod. Request bodies over 1 KB: 413 | POST, PUT, DELETE, OPTIONS 404; 5 KB body 413 |
| traefik | Rate limit 60/s (burst 120) and 40 requests in flight, for all visitors together: Funnel traffic reaches traefik from one address, so the limits can't be per visitor. The pods' CPU and memory limits cap the rest | 300 requests at once: 141 served, 159 got 429, normal again 3 s later |
| traefik | CSP (`default-src 'none'`, self only, no `eval`, Google Fonts), `X-Frame-Options: DENY`, `nosniff`, `no-referrer`, `noindex`, no `Server` banner | headers present; the page runs with no CSP violations |
| Network | Console: in from traefik only, out to the demo NATS only. Detector: out to NATS and the stream server only. Verify (replay): out to NATS only, nothing in. NATS: in from the namespace only, no egress | from the pods, the LAN, the Pi, nas01's SSH, the k8s API, the tailnet and the internet are all refused |
| Pods | non-root console with a read-only root filesystem; CPU and memory limits on every pod | |

The stream server's published port is DNATed by Docker to its container, and NetworkPolicies see the post-DNAT
address, so `deploy.sh` also allows the container's Docker network (on the stream port only). Set
`STREAM_NAT_CIDR` if it can't find it.

## Verdicts, watch rules and alerts (replayed)

**The demo shows the vision model's real verdicts, "also in view", watch-rule matches and alerts, and makes no model
calls: cvkit-verify runs in replay mode and answers each detection from a verdict recorded on an earlier pass of the
same looped feed.** Every replayed event and alert says so: a "replayed" tag on the card, and "recorded ... and
replayed (no live call)" in the event's details.

```sh
python3 -I demo/make_configs.py --demo <demo> --host <stream-host> -n 40   # also writes verify.toml, verify-record.toml
OPENROUTER_API_KEY=... MIN_KEY_USD=0 demo/record.sh <demo> 65             # on nas01: record one loop of every feed
demo/deploy.sh <demo>                                                     # uploads vision-cache.jsonl to the demo NATS
```

- **Record (`record.sh`, nas01 only):** cvkit-verify in record mode from this machine, through a port-forward to the
  demo NATS. The public namespace has no internet and no key. 65 minutes covers one loop of every feed: the
  hour-long building-site and street recordings once, the 5-minute MEVA loops about 12 times. Resumable: a moment
  already recorded is answered from the file. It stops calling the model at `--record-usd` (default US$1) over the
  whole file.
- **Replay (`verify.toml`, the `cvkit-demo-verify` Deployment):** reads the recording from the NATS object store
  `cvkit_vision_cache` and never calls a model. The service drops any API key in this mode, and its NetworkPolicy
  allows only NATS and DNS. A detection with no close recording is published as unverified ("no recorded verdict"),
  and no rule alerts on it.
- **How a recording is found:** the events carry no playback position, and mediamtx restarts a loop whenever its
  ffmpeg does. So a detection is matched to the nearest recording of the same camera, label family and prompt: box
  overlap, and difference hashes of the box and of the whole frame (`components/verify/cvkit_verify/replay.py`).
  Changing a rule's watch phrase changes the prompt for its cameras: record again.
- **Rules (`demo/verify_config.py`):** they replace the KV rules at every start (`rules_from_config`), so a redeploy
  recreates them. The console is read-only, so visitors see them on the Watch rules tab but can't edit them.
  `unverified = false` on all of them: only a recorded verdict alerts. Alerts go to NATS only (`push = false`), and
  the policy gives the pod no route to Telegram, mail or push anyway. Events → "Alerts only" lists them.

| Rule | On | How |
|---|---|---|
| Person on the building site | the 4 building-site recordings | person, cooldown 2 min |
| Vehicle at the pumps | the gas station forecourt (MEVA hospital G4, 3 feeds) | vehicle + watch phrase "a vehicle stopped beside a fuel pump under the canopy", re-arms after 10 min |
| Someone on the stairs at night | the 6 stairwell feeds | person + watch phrase "it is night: ...". The footage's own time of day, since wall-clock `hours` mean nothing on a loop |
| Delivery van or truck | every camera | vehicle + watch phrase "a van, pickup, lorry or truck (not an ordinary car)", re-arms after 15 min |
| Dog or other animal | every camera | animal, `include_others`: also when the model sees an animal elsewhere in the frame |
| Pedestrian in the traffic | the street and intersection recordings | person, `include_others`: a car detection alerts when the model sees people beside it |

Measured on nas01, 11 Dec 2026:

| | |
|---|---|
| Recording | 196 verdicts from `anthropic/claude-haiku-5.5` over 87 minutes, which covers every feed's loop at least once. US$0.093 in all, about US$0.0005 a call |
| Replay, first 30 minutes live | 186 checks with the recording loaded: 127 hits (68%), 45 nearest (24%), 14 misses (8%). So 92% of checks got a recorded verdict. 10 alerts, 0 model calls, US$0 |
| Why not exact matches | The detector doesn't start the same tracks on every pass: only 70% of events have an earlier event within 1.5 s of the same loop position, even with ten earlier loops to choose from. The nearest recording is usually the same object a few seconds earlier or later |
| Loop position | Stable to within ±0.2 s over 7 loops (35 minutes) of a 5-minute feed |

## Privacy and licences

- MEVA actors consented.
- The street and building-site recordings show members of the public at a distance. Show them at tile size,
  don't offer zoom or super-resolution, and keep face and plate enrichment off for site `demo`.
- Keep the credits visible on the demo page.
