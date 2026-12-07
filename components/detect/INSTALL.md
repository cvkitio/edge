# Installing cvkit-detect

cvkit-detect watches IP cameras and reports people, vehicles and animals as events on a NATS JetStream
server. It reads each camera's compressed stream all the time (no decoding) and only decodes and runs
the detector when a camera's frames say something moved. Pick the section for your machine.

| Machine | Detector | Status | Section |
|---|---|---|---|
| Raspberry Pi 5 + Hailo-8L / Hailo-8 AI HAT | Hailo (YOLOv8s) | Production | [Raspberry Pi](#raspberry-pi-5--hailo) |
| Any Linux PC or NAS, x86-64 or arm64 | ONNX Runtime, CPU | Tested end to end | [Docker](#linux-docker) |
| A Kubernetes cluster | ONNX Runtime, CPU | Same image as Docker; first cluster install under test | [Kubernetes](#kubernetes) |
| Mac (Apple Silicon) | ONNX Runtime + CoreML (Neural Engine) | Detector and tests only; run the service in Docker for now | [macOS](#macos) |
| Windows 10/11 | ONNX Runtime, CPU (DirectML untested) | Detector and tests only; run the service in WSL2 + Docker for now | [Windows](#windows) |

What every install needs:

- **Cameras that serve RTSP with H.264 or H.265.** Use each camera's sub-stream (640×360 to 1280×720 at
  10 fps) with a keyframe every second. The full-resolution stream is optional and is used for clips.
- **One username and password that opens the cameras.** Keep it in a secret store and pass it in as the
  environment variables `CAMERA_USER` and `CAMERA_PASS`. Config files only hold `${CAMERA_USER}` and
  `${CAMERA_PASS}` placeholders, so they can be shared or committed.
- **Network access** from the machine to the cameras on TCP 554 (RTSP), plus 80 (HTTP) for discovery.

## Finding the cameras

You don't have to type RTSP URLs. `cvkit_detect.discover` finds the cameras and writes their
`[[camera]]` blocks:

```sh
export CAMERA_USER=... CAMERA_PASS=...          # e.g. CAMERA_PASS="$(op read 'op://vault/item/password')"
python3 -m cvkit_detect.discover --cidr 192.168.1.0/24 > cameras.toml
```

It finds candidates in two ways, then confirms each one:

1. **Subnet scan:** every address in each `--cidr` range with RTSP (TCP 554) open. This works across
   routed networks and VLANs.
2. **ONVIF WS-Discovery:** a multicast probe. This only reaches cameras on the same network segment.
   Turn it off with `--no-onvif`.

Each candidate's maker is identified:

- Axis, through the VAPIX API. Discovery picks a sub-stream resolution of 1280×720 or 1024×768, at the
  configured fps, with a 1 s keyframe interval.
- Hikvision, through ISAPI. The sub-stream is channel 102.
- Tapo and other ONVIF cameras, by trying the usual sub-stream paths.

A camera is written out only after an RTSP DESCRIBE with your credentials succeeds. Cameras are named
`<maker>-<third octet>-<fourth octet>`, for example `axis-1-20` for 192.168.1.20. Addresses that answer but can't be
confirmed are listed as warnings: that usually means wrong credentials.

The service can also discover at every start. Put a `[discover]` section in `detect.toml` instead of
(or as well as) `[[camera]]` blocks:

```toml
[discover]
cidrs = ["192.168.1.0/24", "192.168.2.0/24"]
onvif = false        # true only when the box is on the cameras' network segment
fps = 10
main = false         # true: also record clips from each camera's full-resolution stream
```

Cameras listed by hand keep their names; discovered ones with the same name are skipped.

## Linux (Docker)

Needs Docker on an x86-64 or arm64 machine with at least 2 free cores.

```sh
git clone https://github.com/cvkitio/edge.git && cd edge/components
docker build -f detect/docker/Dockerfile -t cvkit-detect .
mkdir -p ~/cvkit && cp detect/docker/detect.toml ~/cvkit/detect.toml
```

Edit `~/cvkit/detect.toml`: set `site`, and either add a `[discover]` section (above) or paste the
output of `cvkit_detect.discover`. Then run it, with the credentials passed from your secret store:

```sh
docker run -d --name cvkit --restart unless-stopped \
  -e CAMERA_USER -e CAMERA_PASS \
  -v ~/cvkit:/config -v cvkit-data:/data -p 4222:4222 cvkit-detect
docker logs -f cvkit
```

The image contains a NATS JetStream server (port 4222, data in the `cvkit-data` volume), the
Apache-2.0 YOLOX tiny and s models, and the motion inspector.

## Kubernetes

Written for k3s (single node, CPU only); any cluster with a default StorageClass works the same way. One pod runs the detector and its own NATS server. Cameras are
discovered at start-up.

1. **Build and push the image** from a clean checkout of a known commit (no image is published yet).
   `git archive` keeps untracked files in your working tree out of the image:

   ```sh
   git clone https://github.com/cvkitio/edge.git && cd edge
   TAG=$(git rev-parse --short HEAD)
   rm -rf /tmp/cvkit-build && mkdir /tmp/cvkit-build && git archive HEAD components | tar -x -C /tmp/cvkit-build
   cd /tmp/cvkit-build/components
   docker build -f detect/docker/Dockerfile -t <registry>/cvkit-detect:$TAG .
   docker push <registry>/cvkit-detect:$TAG
   ```

   **A cluster-local registry on k3s** (a NodePort, here 32000): forward it to the *same* local port, so
   the name you push to is the name the nodes pull. Docker allows plain HTTP to localhost.

   ```sh
   kubectl -n <registry-namespace> port-forward svc/registry 32000:5000 &   # must print "Forwarding from 127.0.0.1:32000"
   docker tag <registry>/cvkit-detect:$TAG localhost:32000/cvkit-detect:$TAG
   docker push localhost:32000/cvkit-detect:$TAG
   curl -s localhost:32000/v2/cvkit-detect/tags/list                       # your tag must be listed
   ```

   If the port-forward fails ("address already in use"), the push goes to whatever already listens on
   that port: stop that first. In the manifest, use `image: localhost:32000/cvkit-detect:<tag>`.

2. **Copy the manifest out of the repo and edit the copy** (editing it in place conflicts on the next pull):

   ```sh
   cp detect/deploy/k8s/cvkit-detect.yaml ~/cvkit-detect.yaml
   ```

   - set `image:`
   - in the ConfigMap, set `site` and the `[discover] cidrs` ranges of your cameras
   - optional: `[mv] enabled = false` turns off the motion-vector scores (a sub-stream decode per camera
     while its gate is open)

3. **Create the credentials Secret.** The values come from your secret store and are never written to a
   file. Check the item's field names first with `op item get <item> --vault <vault>`; if the item title
   contains `:` or `/`, use its ID. The manifest creates the namespace, so create it the idempotent way:

   ```sh
   kubectl create namespace cvkit-detect --dry-run=client -o yaml | kubectl apply -f -
   kubectl -n cvkit-detect create secret generic cvkit-cameras \
     --from-literal=CAMERA_USER="$(op read 'op://<vault>/<item>/username')" \
     --from-literal=CAMERA_PASS="$(op read 'op://<vault>/<item>/password')"
   ```

4. **Apply the manifest and watch it start:**

   ```sh
   kubectl apply -f ~/cvkit-detect.yaml
   kubectl -n cvkit-detect rollout status deploy/cvkit-detect
   kubectl -n cvkit-detect logs -f deploy/cvkit-detect
   ```

   "Rolled out" only means the container started. Discovery and the first `status` line take another
   30-40 s. You should see a `discover: N addresses answer` line, one `discover: <name> <maker> <model>
   <codec>` line per camera, then a `status` line every 30 s. In that line, each camera should show
   `"state": "playing"` and an `fps` close to the camera's frame rate.

   To re-run discovery by hand inside the pod:
   `kubectl -n cvkit-detect exec deploy/cvkit-detect -- python3 -m cvkit_detect.discover --cidr <range>`.

5. **Check that events arrive.** Walk in front of a camera. The log shows a line such as
   `axis-1-20 start person track=3 conf=0.81`. Events are stored on the pod's NATS server, under
   `events.detect.<site>.<camera>`. To read them from your machine:

   ```sh
   kubectl -n cvkit-detect port-forward svc/cvkit-detect-nats 4222:4222 &
   nats --server nats://127.0.0.1:4222 sub 'events.detect.>'
   ```

   `nats` is the NATS CLI.

**Pod networking:** pods reach routed camera networks like any other host, but multicast does not
cross the pod network. Keep `onvif = false` and give `cidrs`.

**Sizing (CPU):** the detector handles about `fps ÷ (10 × gate duty)` cameras. Run
`python -m cvkit_detect.bench --model /opt/cvkit/models/yolox_tiny.onnx` inside the pod to measure fps on
your nodes. On a 2019 Xeon Silver, YOLOX-tiny managed 29 fps, which is about 17 cameras at 17% duty.
For more cameras, raise the CPU limit and `slots`, or use `yolox_nano`.

Check the first few `status` lines. `slot_waits` climbing, `denied` rising in `tier1`, and the pod
pinned at its CPU limit mean the detector can't keep up. In a test with 14 cameras, three cameras whose
gate never closed (`gate_duty` 1.0) were enough to saturate the default 6-CPU limit with 4 slots. Your
options:

- raise the CPU limit and `slots`
- switch to `yolox_nano`
- find out why those gates stay open (see [Tuning Tier 0](README.md#tuning-tier-0))

**Camera names** are `<maker>-<third octet>-<fourth octet>` of the address. Two ranges that share the
last two octets (10.45.81.5 and 10.46.81.5) collide, and the second is skipped: scan them in separate
deployments, or name those cameras by hand.

**Removing it:** `kubectl delete namespace cvkit-detect`. This also deletes the event store and the clips.

## Raspberry Pi 5 + Hailo

Production setup. Needs Raspberry Pi OS (Debian trixie, 64-bit) with the AI HAT's `hailo-all`
package, and `nats-server`. See [README.md, "Install on an edge box"](README.md#install-on-an-edge-box)
for the NATS leaf configuration that forwards events to a hub. Then, from a checkout:

```sh
components/detect/deploy/sync.sh pi@<edge>              # runs the tests, copies the code
ssh pi@<edge> 'sudo bash cvkit-detect/deploy/install.sh'
```

`install.sh` creates the `cvkit` user, a venv at `/opt/cvkit/venv` and the `cvkit-detect` systemd unit.
It also writes `/etc/cvkit/detect.toml` from `config.example.toml`, but only if that file is absent.
Edit that file to add your cameras, or a `[discover]` section. Put the credentials in a root-only
environment file:

```sh
sudo install -m 0600 /dev/null /etc/cvkit/cameras.env
sudoedit /etc/cvkit/cameras.env           # CAMERA_USER=...  CAMERA_PASS=...
sudo systemctl edit cvkit-detect          # [Service]  EnvironmentFile=/etc/cvkit/cameras.env
sudo systemctl restart cvkit-detect
journalctl -u cvkit-detect -f
```

Keep the kernel on 6.12: on 6.18 the Hailo dropped off PCIe.

## macOS

The full service runs on macOS in Docker for now, as in the Linux section; Docker on a Mac has no
Neural Engine. A native macOS service, with GStreamer from Homebrew and the detector on the Neural
Engine, is not built yet. The detector, its tests and the benchmark already run natively:

```sh
cd edge/components/detect
python3 -m venv .venv && .venv/bin/pip install numpy opencv-python-headless onnxruntime nats-py av pytest
.venv/bin/python -m pytest -q tests/test_detectors.py tests/test_events.py tests/test_motionvectors.py
.venv/bin/python -m cvkit_detect.bench --model yolox_s.onnx --providers CoreML -n 100
```

On an M6 Mac mini, the CoreML provider ran YOLOX-s at 63 fps (36 cameras at 17% duty) and YOLOX-tiny
at 167 fps. Results from every push are in the project's Mac CI.

## Windows

The full service runs on Windows in WSL2 with Docker, as in the Linux section. Natively, the detector
and its tests run with Python 3.12. Install the Microsoft Visual C++ 2015-2022 x64 redistributable first,
or `import onnxruntime` fails with "DLL load failed".

```powershell
py -3.12 -m venv .venv; .venv\Scripts\pip install numpy opencv-python-headless onnxruntime nats-py pytest
.venv\Scripts\python -m pytest -q tests\test_detectors.py tests\test_events.py
.venv\Scripts\python -m cvkit_detect.bench --model yolox_nano.onnx -n 100
```

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `environment variable CAMERA_PASS is not set` | The Secret or environment file isn't passed in (`-e`, `envFrom`, `EnvironmentFile`). |
| `discover: no confirmed stream ... : <addresses>` | Wrong credentials, or the device isn't a camera. Check one with `ffprobe rtsp://...`. |
| `no cameras` at start | Discovery found nothing. Check the `cidrs`, and that TCP 554 is reachable from the pod or host. |
| Memory climbs steadily (tens of MB a minute) | An image older than b699c28 (the motion-vector decoder leaked). Rebuild, or set `[mv] enabled = false`. |
| A camera stays `"state": "reconnecting"` | The camera refused the stream (session limit, wrong path) or the network dropped. |
| `slot_waits` keeps rising | The detector can't keep up. Use a smaller model, more CPU or more `slots`. |
