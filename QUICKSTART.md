# cvkit quickstart

See cvkit detect people, vehicles and animals on your own camera in about five minutes.

You need:

- a Linux PC, NAS or ARM board (x86-64 or arm64) with 2 free cores and
  [Docker](https://docs.docker.com/engine/install/) (Docker Compose v2 is included);
- a camera on the same network that serves RTSP with H.264 or H.265, and its username and password. Most
  Axis, Hikvision, Tapo, Reolink (mains-powered) and ONVIF cameras do.

## 1. Install and watch the demo

```sh
curl -fsSL https://raw.githubusercontent.com/cvkitio/edge/main/install.sh | sh
```

The script puts `compose.yaml` in `~/cvkit` and pulls the `ghcr.io/cvkitio/cvkit-detect` image (about
360 MB). It then plays a bundled sample video until cvkit has detected a few things:

```
Playing the demo video. Detections appear below as they happen (at most 180s).
  detected: person track=1 conf=0.90
  detected: car track=4 conf=0.95
  detected: person track=15 conf=0.86
```

Want to read it first? [install.sh](install.sh) is short. Nothing changes outside `~/cvkit` apart from
Docker itself: one image and one volume.

## 2. Point it at your cameras

```sh
cd ~/cvkit
docker compose run --rm cvkit setup
```

Setup scans your network for RTSP cameras and asks for the camera login. Only cameras that accept the login
are written to `~/cvkit/cvkit/detect.toml`. The login is stored in `~/cvkit/cvkit/cameras.env`, readable
only by you, and never leaves the machine.

```
Scanning 192.168.1.0/24 for RTSP cameras (about a minute)...
  found tapo-1-23            tapo  (h264)
Wrote /config/detect.toml
```

No camera found? Check the login, and that RTSP is turned on in the camera's settings (port 554). It is
often off by default; Tapo cameras also need a camera account set up in the Tapo app.

## 3. Run it

```sh
docker compose up -d && docker compose logs -f
```

```
cvkit_detect: tapo-1-23 start person track=11 conf=0.85
cvkit_detect: tapo-1-23 start car track=15 conf=0.73
cvkit_detect: summary: 1/1 camera(s) playing, 4 event(s) published, gates open: tapo-1-23
```

It keeps running and restarts with the machine. Stop it with `docker compose down`.

Open **http://127.0.0.1:8090/** on the same machine to see recent detections, newest first, each with
the picture the detector saw. On a headless box, run `ssh -L 8090:127.0.0.1:8090 <the box>` from your
computer and open the same address there. The page has no login, so it listens only on the machine
itself. See `CVKIT_VIEW_LISTEN` in `compose.yaml` to change that.

## What you have

- **Detections** as events on a NATS JetStream server at `127.0.0.1:4222`, subject `events.detect.>`,
  with a still of each. [components/detect/examples/consume.py](components/detect/examples/consume.py)
  shows how to read them from your own code.
- **Nothing sent anywhere.** Detection runs on your machine. No account is needed, and the camera
  login stays on the machine.
- **Little CPU.** Each camera's compressed stream is watched all the time, and frames are decoded for
  the detector only when something moves.

Next: other machines (Raspberry Pi with Hailo, Mac, Windows, Kubernetes), battery cameras and tuning are
in [components/detect/INSTALL.md](components/detect/INSTALL.md).

## Troubleshooting

| You see | Do |
|---|---|
| `can't talk to Docker` | Start Docker, or `sudo usermod -aG docker $USER` and log in again |
| `Docker Compose v2 is missing` | Install the `docker-compose-plugin` package |
| Setup finds nothing | Pass your network: `docker compose run --rm cvkit setup --cidr 192.168.1.0/24` |
| A camera shows `last_error` in the summary | Use its sub-stream (640×360 to 1280×720); see INSTALL.md |

Something else? [Open an issue](https://github.com/cvkitio/edge/issues/new/choose).
