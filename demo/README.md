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
python3 -I demo/make_configs.py --demo <demo> --host <stream-host> -n 40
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

## Privacy and licences

- MEVA actors consented.
- The street and building-site recordings show members of the public at a distance. Show them at tile size,
  don't offer zoom or super-resolution, and keep face and plate enrichment off for site `demo`.
- Keep the credits visible on the demo page.
