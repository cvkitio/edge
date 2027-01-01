# cvkit platform

Monorepo for the cvkit edge camera processing platform.

## Components

| Component | Path | Purpose |
|-----------|------|---------|
| **emd** | `components/emd/` | Edge motion detector — RTSP camera processing, z-score detection, clip recording |
| **autotune** | `components/autotune/` | Parameter search & tuning — optimises emd detector thresholds |
| **postprocess** | `components/postprocess/` | Event pipeline — picks up motion events and processes them (S3 upload, webhooks) |
| **detect** | `components/detect/` | On-device object detection on a Raspberry Pi 5 + Hailo — YOLO, tracking, events to NATS via a leaf node |
| **verify** | `components/verify/` | Tier 2 on nas01 — vision-model check of detections, cross-camera dedupe, alerts, monthly model benchmark |

## Shared Infrastructure

All components communicate via **NATS JetStream**. See `deploy/` for Kubernetes manifests and Docker Compose for local development.

### NATS Subject Schema

| Subject | Publisher | Consumer |
|---------|-----------|----------|
| `events.raw.<site>.<camera>` | emd | autotune, postprocess |
| `events.detect.<site>.<camera>` | detect (edge, via leaf node) | hub `DETECT` stream consumers |
| `snapshots.<site>.<camera>.<event_id>` | detect | hub `DETECT` stream consumers |
| `events.verified.<site>.<camera>` | verify | hub `VERIFIED` stream consumers |
| `alerts.<site>.<camera>` | verify | hub `VERIFIED` stream consumers, push sinks |
| `events.confirmed.<site>.<camera>` | postprocess | — |
| `events.suppressed.<site>.<camera>` | postprocess | — |
| `clips.uploaded.<site>.<camera>` | postprocess | — |
| `events.feedback.<site>.<camera>` | operator | autotune |
| `config.history.<site>.<camera>` | autotune | — |

## Try it on your own camera

```sh
curl -fsSL https://raw.githubusercontent.com/cvkitio/edge/main/install.sh | sh
```

This needs Linux and Docker. It plays a demo video, then tells you the one command that finds your cameras.
The five-minute walkthrough is in [QUICKSTART.md](QUICKSTART.md).

### What it doesn't do yet

- **No alerts.** It detects people, vehicles, dogs and cats and keeps them (with a picture) on your machine for up to
  7 days, but it doesn't notify your phone. The cloud check that turns detections into alerts
  (`components/verify`) runs only in our own deployment so far, and has no quickstart.
- **Linux with Docker only.** The Raspberry Pi + Hailo, macOS and Windows packages can be built from this repo
  but aren't published. The Docker image is also built for arm64 (Raspberry Pi 5), where it detects on the CPU;
  that build isn't tested on a real Pi yet.
- **No recording timeline and no login.** It isn't an NVR: there's no playback of continuous recording, and
  nothing here has user accounts, so keep it on your own network.
- **It needs spare CPU.** The detector runs on the CPU. On a small or busy machine it can run too slowly to
  confirm anything; the installer tells you if that happens.

### Feedback

Tried it? Whether it worked or not, we'd like to hear:
[open an issue](https://github.com/cvkitio/edge/issues/new) with what you ran it on and what you saw.

## Develop locally

```bash
# Build everything
make build

# Start local dev stack (Docker Compose)
make deploy-local
```

## Deploy to Kubernetes

```bash
# Apply all resources to the cvkit namespace
kubectl apply -k deploy/k8s/
```

## Documentation

See `docs/` for architecture, API reference, and deployment guides.
