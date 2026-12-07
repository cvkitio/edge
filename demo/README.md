# cvkit public demo

A read-only cvkit that anyone can open from cvkit.net. It shows real detections on a wall of
synthetic cameras: public, licence-safe recordings replayed as RTSP streams.

```
 recordings (CC BY / PD)        stream server              edge box                    cvkit+ cloud (demo)
 build_feeds.py ──────────▶ mediamtx, loops each ──▶ cvkit-detect (Pi 5 + Hailo) ──leaf──▶ NATS hub ──▶ console, read-only
 640x360, 10 fps, H.264     file as rtsp://…/<name>   gate, YOLO, events, clips   (dials out)               demo login on cvkit.net
```

## Build the feeds

```sh
python3 -I demo/build_feeds.py --csv <datasets>/demo-feeds.csv --out <demo> -n 40
python3 -I demo/make_configs.py --demo <demo> --host <stream-host> -n 40
DEMO=<demo> docker compose -f demo/compose.yml up -d
```

- **What it keeps:** only footage that may be shown publicly and used commercially, recorded from static cameras:
  CC BY 4.0, CC BY-SA, and the Public Domain Mark.
- **What it drops:** anything NC or ND, anything "research only", and VIRAT (internal only).
- **Encoding:** each feed is re-encoded as a camera sub-stream: H.264, 640x360, 10 fps, 1 s GOP, no B-frames.
- **Credits:** `ATTRIBUTION.md` lists the credits the demo page must show.
- **First build (40 feeds, 2 GB):**
  - 26 MEVA (school, bus station, hospital, admin; some thermal)
  - 4 CAVIAR lobby
  - 4 hour-long building-site CCTV recordings
  - 4 hour-long Montréal street-corner recordings
  - 2 Vancouver intersection recordings
- **Server cost:** serving all 40 takes about 11% of one nas01 core, because mediamtx loops with `-c copy` and doesn't re-encode.

## Privacy and licences

- MEVA actors consented.
- The street and building-site recordings show members of the public at a distance. Show them at tile size,
  don't offer zoom or super-resolution, and keep face and plate enrichment off for site `demo`.
- Keep the credits visible on the demo page.
