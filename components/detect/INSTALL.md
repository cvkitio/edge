# Installing cvkit-detect

cvkit-detect watches IP cameras and reports people, vehicles and animals as events on a NATS JetStream
server. It reads each camera's compressed stream all the time (no decoding) and only decodes and runs
the detector when a camera's frames say something moved. Pick the section for your machine.

| Machine | Get it | Detector | Section |
|---|---|---|---|
| Any Linux PC or NAS, x86-64 or arm64 | **available now:** `ghcr.io/cvkitio/cvkit-detect` + `compose.yaml` ([QUICKSTART.md](../../QUICKSTART.md)) | ONNX Runtime, CPU | [Docker](#linux-docker) |
| A Kubernetes cluster | **available now:** the same image | ONNX Runtime, CPU | [Kubernetes](#kubernetes) |
| Raspberry Pi 5 + Hailo-8L / Hailo-8 AI HAT | `cvkit-detect_<version>_arm64.deb`: not published yet, [build it](#building-the-packages-yourself) | Hailo (YOLOv8s) | [Raspberry Pi](#raspberry-pi-5--hailo) |
| Mac (Apple silicon) | `cvkit-detect-<version>-macos-arm64.tar.gz`: not published yet | ONNX Runtime + CoreML (Neural Engine) | [macOS](#macos) |
| Windows 10/11 x64 | `cvkit-detect-<version>-windows-x64.zip`: not published yet | ONNX Runtime, DirectML or CPU | [Windows](#windows) |

**Packages:** there is no packaged release yet. The Docker image is published, and the Pi, Mac and Windows
packages come with the first release on the [GitHub releases](https://github.com/cvkitio/edge/releases)
page. To try cvkit before then, use the Docker image, which also runs on a Raspberry Pi 5 (CPU detector,
no Hailo). Each release will come with a `SHA256SUMS` file. Check what you downloaded before running it:
`sha256sum -c SHA256SUMS --ignore-missing` (Linux), `shasum -a 256 -c SHA256SUMS --ignore-missing`
(macOS), or `Get-FileHash <file>` (Windows) and compare. Every download runs a first-time setup that
finds your cameras (see below), asks for their username and password, stores them only on that machine,
and then shows detections as they happen plus a one-line summary every 30 s. `demo` runs the bundled
sample video, so you can see detections before setting up any camera. How the artefacts are built and
tested: [release/build.sh](../../release/build.sh).

What every install needs:

- **Cameras that serve RTSP with H.264 or H.265.** Use each camera's sub-stream (640×360 to 1280×720 at
  10 fps) with a keyframe every second. The full-resolution stream is optional and is used for clips.
  Battery cameras that sleep (Reolink Argus and similar) serve no RTSP of their own: see
  [Battery and solar cameras](#battery-and-solar-cameras).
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
  Multi-sensor models (such as the P37xx and P47xx panoramic cameras) get one stream per sensor:
  sensor 1 is named `axis-<a>-<b>`, the others `axis-<a>-<b>-2`, `-3`, and so on.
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

Needs Docker on an x86-64 or arm64 machine with at least 2 free cores. The quickest way is the one-command
install in [QUICKSTART.md](../../QUICKSTART.md). By hand, put
[compose.yaml](docker/compose.yaml) in a new folder, then:

```sh
docker pull ghcr.io/cvkitio/cvkit-detect                  # amd64 and arm64
mkdir -p cvkit && docker compose run --rm cvkit setup --cidr 192.168.1.0/24   # your camera network
docker compose up -d && docker compose logs -f
```

`setup` scans the network, asks for the camera login, and writes `./cvkit/detect.toml` and
`./cvkit/cameras.env` (mode 0600). Without a config the container runs the demo video. The compose file
uses host networking, so NATS JetStream is on `127.0.0.1:4222`; events are under `events.detect.>`.

The image has no GPL code: it builds its own LGPL FFmpeg (H.264/H.265 decoders only) for GStreamer and
PyAV, and copies in only the GStreamer plugins the pipeline uses. See
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

### Build the image yourself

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

## Building the packages yourself

Until the first release, the `.deb` can be built on any Linux machine with Docker (the arm64 build runs
under QEMU):

```sh
git clone https://github.com/cvkitio/edge.git && cd edge
STAGE=build release/build.sh deb          # output: dist/<version>/cvkit-detect_<version>_arm64.deb
```

The Docker image builds the same way (`release/build.sh docker`). The macOS and Windows packages are
built and tested on a Mac and a Windows machine: see [release/build.sh](../../release/build.sh).

## Raspberry Pi 5 + Hailo

Needs Raspberry Pi OS (Debian trixie, 64-bit) with the AI HAT's `hailo-all` package
(`sudo apt install hailo-all`). Download `cvkit-detect_<version>_arm64.deb`, then:

```sh
sudo apt install ./cvkit-detect_<version>_arm64.deb    # pulls GStreamer, OpenCV and PyAV from the OS
sudo cvkit setup                                       # find cameras, ask for their login
sudo systemctl restart cvkit-detect
journalctl -u cvkit-detect -f
```

The package:

- creates the `cvkit` user and the `cvkit-detect` systemd unit, and starts it;
- writes `/etc/cvkit/detect.toml` only if it doesn't exist (the demo video until `cvkit setup` runs);
  upgrades and `apt purge` never change it or `/etc/cvkit/cameras.env`;
- starts its own NATS JetStream server on `127.0.0.1:4222` (store in `/var/lib/cvkit/nats`) when nothing
  answers there. If the box already runs `nats-server`, for example as a leaf node of a hub (see
  [README.md, "Install on an edge box"](README.md#install-on-an-edge-box)), cvkit-detect uses that one.

Without a Hailo, the package still installs (`hailo-all` is a recommendation). Set
`model.backend = "onnx"` and `model.onnx_model` in `/etc/cvkit/detect.toml`, and
`sudo apt install python3-onnxruntime`.

Keep the kernel on 6.12: on 6.18 the Hailo dropped off PCIe.

Licences: the package itself contains no FFmpeg. `hailo-all` depends on `gstreamer1.0-libav` and
`python3-opencv`, which bring in Debian's FFmpeg; Debian builds it with GPL parts enabled.

### Upgrading a Pi installed with install.sh

The `.deb` replaces the `/opt/cvkit/venv` install. Your `/etc/cvkit/detect.toml` and its credentials are
kept as they are.

```sh
sudo cp -a /etc/cvkit /root/cvkit-etc-backup-$(date +%F)          # keep a copy of the config
sudo systemctl stop cvkit-detect
sudo mv /etc/systemd/system/cvkit-detect.service /root/cvkit-detect.service.install-sh   # the old unit shadows the packaged one
sudo apt install ./cvkit-detect_<version>_arm64.deb                # installs, enables and starts the new unit
systemctl cat cvkit-detect | head -3                               # must show /usr/lib/systemd/system/cvkit-detect.service
journalctl -u cvkit-detect -f                                      # cameras "playing", events as before
```

Drop-ins in `/etc/systemd/system/cvkit-detect.service.d/` still apply. Once it runs well, remove the old
venv and inspector with `sudo rm -rf /opt/cvkit/venv /opt/cvkit/lib`. To go back: `sudo apt remove
cvkit-detect`, move the old unit back, `sudo systemctl daemon-reload && sudo systemctl start cvkit-detect`.

### From source (install.sh)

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

## macOS

Apple silicon, macOS 15 or later. Download `cvkit-detect-<version>-macos-arm64.tar.gz`, then in Terminal:

```sh
cd ~/Downloads && tar xzf cvkit-detect-<version>-macos-arm64.tar.gz
cd cvkit-detect-<version>-macos-arm64 && ./cvkit          # first run: find cameras, ask for the login, start
./cvkit demo                                              # or: the sample video, no cameras needed
```

Everything is inside that folder (Python, GStreamer, ONNX Runtime with CoreML, nats-server, the models).
Video is decoded with VideoToolbox where GStreamer picks it, and the detector runs on the Neural Engine
through CoreML.
Your config and camera login go to `~/Library/Application Support/cvkit/` (`./cvkit paths`), so a newer
release can be unpacked next to the old one. Events are on NATS at `127.0.0.1:4222`.

The bundle isn't signed yet. Downloaded with a browser, macOS quarantines it and refuses to run it
("cannot be opened because the developer cannot be verified"). Clear the flag once:
`xattr -dr com.apple.quarantine cvkit-detect-<version>-macos-arm64`. Downloads with `curl` aren't
quarantined.

The bundle has no PyAV (every PyAV wheel includes GPL x264/x265), so the motion-vector shadow scores
(`[mv]`) are off. Detection, gating, events, clips and stills don't need them.

### From source

The detector, its tests and the benchmark run in a plain venv:

```sh
cd edge/components/detect
python3 -m venv .venv && .venv/bin/pip install numpy opencv-python-headless onnxruntime nats-py av pytest
.venv/bin/python -m pytest -q tests/test_detectors.py tests/test_events.py tests/test_motionvectors.py
.venv/bin/python -m cvkit_detect.bench --model yolox_s.onnx --providers CoreML -n 100
```

To build the whole bundle: `python3 release/bundle.py --target macos-arm64` (needs Xcode's command line
tools for the inspector library).

On an M6 Mac mini, the CoreML provider ran YOLOX-s at 63 fps (36 cameras at 17% duty) and YOLOX-tiny
at 167 fps. Results from every push are in the project's Mac CI.

## Windows

Windows 10 or 11, x64. Download `cvkit-detect-<version>-windows-x64.zip`, right-click it, choose
**Extract All**, open the folder and double-click `cvkit.cmd`, or in PowerShell:

```powershell
Expand-Archive cvkit-detect-<version>-windows-x64.zip -DestinationPath $HOME\cvkit
& "$HOME\cvkit\cvkit-detect-<version>-windows-x64\cvkit.cmd"          # first run: find cameras, ask for the login, start
& "$HOME\cvkit\cvkit-detect-<version>-windows-x64\cvkit.cmd" demo     # or: the sample video
```

Everything is inside the folder (Python, GStreamer, ONNX Runtime with DirectML and CPU, nats-server, the
models). Video is decoded in software for now: the GPU decoders (D3D11, NVDEC, Quick Sync) aren't in the
bundle until they've been tested on a PC with a GPU. The detector uses DirectML when Windows has a
DirectX 12 GPU, otherwise the CPU. The config and camera login go to `%APPDATA%\cvkit\`, data to `%LOCALAPPDATA%\cvkit\data`.
If the PC lacks the Microsoft Visual C++ 2015-2022 runtime, `cvkit.cmd` installs it with `winget` first
(Windows asks for permission). Windows Firewall may ask about `nats-server.exe`: it listens on
127.0.0.1 only, so you can choose **Cancel**.

The zip isn't code-signed yet, so SmartScreen may warn ("Windows protected your PC"): choose
**More info**, then **Run anyway**. As on macOS, there's no PyAV, so the `[mv]` scores are off.

To start cvkit at logon, create a scheduled task that runs `cvkit.cmd run` "At log on" for your user
(Task Scheduler, or `schtasks /Create /SC ONLOGON /TN cvkit /TR "<folder>\cvkit.cmd run"`).

### From source

The detector and its tests run with Python 3.12. Install the Microsoft Visual C++ 2015-2022 x64
redistributable first, or `import onnxruntime` fails with "DLL load failed".

```powershell
py -3.12 -m venv .venv; .venv\Scripts\pip install numpy opencv-python-headless onnxruntime nats-py pytest
.venv\Scripts\python -m pytest -q tests\test_detectors.py tests\test_events.py
.venv\Scripts\python -m cvkit_detect.bench --model yolox_nano.onnx -n 100
```

To build the whole bundle on Linux: `python3 release/bundle.py --target windows-x64` (needs
`x86_64-w64-mingw32-gcc` for the inspector DLL; `release/targets/windows.sh build` runs it in a container).

## Battery and solar cameras

Battery cameras such as the Reolink Argus range sleep most of the time and serve no RTSP (no TCP port
answers while they sleep). They wake for their own PIR motion, on a schedule, or when the Reolink app asks,
using Reolink's own UDP protocol. cvkit-detect handles them with `mode = "wake"`. It opens the camera's
stream only for a short look: every `wake_every` seconds, when the camera reports motion, or when you
press **Wake now** in the console. It runs `wake_seconds` of frames through the same detector and events
as any other camera, then closes the stream so the camera can sleep again.

```
cvkit-detect ──RTSP (only during a look)──▶ Neolink bridge ──Reolink UDP protocol──▶ battery camera
     ▲                                          │
     └──MQTT neolink/<camera>/status/motion─────┘ (via mosquitto)
```

### The bridge runs separately (licence)

cvkit doesn't speak Reolink's protocol itself. The open-source bridge is
[Neolink](https://github.com/QuantumEntangledAndy/neolink). It wakes the camera when an RTSP client
connects, serves the stream as ordinary RTSP, and publishes the camera's motion and battery level over MQTT.
Neolink is **AGPL-3.0**. cvkit artefacts must stay MIT/LGPL-compatible, so:

- Neolink runs as **its own container**, from its upstream image, unmodified.
- cvkit-detect talks to it only over the network: RTSP for frames, MQTT for motion alerts.
- No Neolink code is copied into, linked into or shipped with any cvkit artefact. cvkit's MQTT client
  (`cvkit_detect/wake.py`) is a small MQTT 3.1.1 subscriber written for cvkit.
- If you change Neolink and offer it to others over a network, the AGPL applies to your changes.
  Running the upstream image unmodified for yourself puts no obligation on cvkit.

### Set it up

Example files are in [examples/battery/](examples/battery/):

| File | What it is |
|---|---|
| `neolink.toml.example` | The bridge config for one camera: UID, camera login, RTSP user, `idle_disconnect = true`, MQTT motion. It holds passwords, so it becomes a Secret or a `chmod 600` file. It is never committed. |
| `compose.yaml` | Docker Compose: Neolink + mosquitto + cvkit-detect on host networking. The bridge login comes from `bridge.env`. |
| `k8s.yaml` | Kubernetes: a Neolink + mosquitto pod and a Service next to `deploy/k8s/cvkit-detect.yaml`. The config comes from the `neolink-config` Secret, and the bridge login is added to the `cvkit-cameras` Secret. |
| `detect.toml.example` | The `[mqtt]` and `[[camera]]` blocks for detect.toml. |

The detect.toml part:

```toml
[mqtt]
url = "mqtt://127.0.0.1:1883"          # the broker Neolink publishes to; username/password as ${VARS}

[[camera]]
name = "gate"
url = "rtsp://${CAMERA_BRIDGE_USER}:${CAMERA_BRIDGE_PASS}@127.0.0.1:8554/gate/subStream"
codec = "h264"                         # set it: "auto" would wake the camera at every start just to ask
mode = "wake"                          # "always" (default) streams all the time
wake_every = 600                       # seconds between scheduled looks (default 600)
wake_seconds = 6                       # frames per look, counted from the first frame (default 6)
wake_on_motion = true                  # also look when the camera reports motion (default true)
# motion_topic = "neolink/gate/status/motion"   # default; any topic with "on" or {"occupancy": true} works
# wake_min_gap = 30                    # never start a look sooner than this after the last one ended
# wake_timeout = 20                    # no picture this long after opening: the look failed
```

How a look runs:

- Only one look is open at a time.
- Motion alerts that arrive during a look, or within `wake_min_gap` after it, merge into one look.
- When a look gets no picture (camera out of Wi-Fi range, battery flat, bridge down), the next scheduled
  look waits longer: 1×, 2×, 4× the interval, up to an hour.
- After three failed looks in a row the camera shows as `unreachable`.
- A motion alert still triggers a look straight away.
- The gate is bypassed: each frame of a look goes straight to the detector, because a few seconds of
  frames give the gate no quiet baseline to learn. Leave `main_url` unset: a second stream doubles the
  camera's awake time.

### What you see

The `edge.status` heartbeat reports a battery camera with:

- `"mode": "wake"`;
- `"state"`: `asleep`, `waking` (stream opened, no picture yet), `awake` or `unreachable`;
- a `wake` block with `last_wake`, `last_reason` (`schedule`, `motion` or `request`), `next_wake`,
  `wakes`, `failures` and `motion_events`.

`edge.wake.<site>.<camera>` (request/reply) asks for a look now. It respects `wake_min_gap` and never
opens a second look.

In the console's Cameras tab, a battery camera shows `asleep` in grey, never as a fault. Its tile adds
"Battery camera · last look 14:02 (motion) · next 14:12". The tile and the large view show the picture
from the last look, labelled as such. The large view explains that the camera sleeps and has a **Wake now**
button for owners. Each wake costs battery, so reviewers and viewers can't press it.

### How often to look: 10 minutes by default

The default is a look **every 10 minutes (`wake_every = 600`) plus a look on every motion alert**.
Use 15 minutes (`900`) for a 3 W panel, for no panel, or for a high-latitude winter. A look every minute
is allowed (`wake_every = 60` is the minimum), but cvkit-detect logs a warning below 300 s, because the
battery will run down. Lower `wake_every` only on mains power, or for a short while.

**Sourced figures** (Reolink and Neolink documentation, December 2026):

- **Battery capacity:** Argus 3 Pro 6000 mAh [1], Argus 4 Pro 5000 mAh [2].
- **Reolink's battery-life figures** assume 300 s of activity a day. On that basis a full charge lasts
  about 5 months on an Argus 3 Pro and 2 months on an Argus 4 / 4 Pro [3].
- **Solar panels:** Reolink's panels are 3 W, and Solar Panel 2 is 6 W [4]. Reolink says 20 minutes of
  sun a day (3 W) or 10 minutes (6 W) keeps a camera running at that 300 s/day rate [3].
- **Winter sun:** most locations get 2–4 peak sun hours a day, and heavy overcast cuts output by 70–90% [5].
- **Neolink's idle tail:** with `idle_disconnect = true`, Neolink drops the camera 30 s after the last
  client leaves [6]. So each look keeps the camera awake about 30 s beyond the window.

**Estimates** (ours, derived from the figures above; not measured on a camera):

- **Battery energy:** about 21.6 Wh (Argus 3 Pro) or 18 Wh (Argus 4 Pro), assuming a 3.6 V nominal cell.
- **Power while awake:** 21.6 Wh over 150 days × 300 s is about 1.7 W (Argus 3 Pro). 18 Wh over
  60 days × 300 s is about 3.6 W (Argus 4 Pro). We use 2 W below.
- **One look:** about 5 s to wake and connect, plus the 6 s window, plus Neolink's 30 s tail, so about
  40 s awake. That is about 0.02 Wh, or about 0.006 Wh without the tail.
- **Solar input on a winter day:** a 6 W panel × 2 peak sun hours × 60% efficiency (the efficiency
  Reolink uses in [3]) gives about 7 Wh on a clear day and 0.7–2 Wh overcast. A 3 W panel gives half that.

| `wake_every` | Looks a day | Awake a day (est.) | Energy a day (est.) | Full battery alone (est., 21.6 Wh) | Kept up by (est., winter) |
|---|---|---|---|---|---|
| 60 s | 1440 | 16 h | ~32 Wh | < 1 day | nothing on solar: more than a 6 W panel makes in 4 peak hours |
| 300 s | 288 | 3.2 h | ~6.4 Wh | ~3 days | a 6 W panel only on clear days |
| **600 s (default)** | 144 | 1.6 h | ~3.2 Wh | ~7 days | a 6 W panel on clear days; the battery covers about a week of overcast |
| 900 s | 96 | 1.1 h | ~2.1 Wh | ~10 days | a 3 W panel on clear days, a 6 W panel with margin |
| 1800 s | 48 | 0.5 h | ~1.1 Wh | ~20 days | a 3 W panel with margin |

Add each motion look on top. Motion looks are the useful ones, so the schedule mainly answers "is the
camera still there, and what does it see now". **Wake now** in the console costs one look per press.

Limits we know of:

- **Motion alerts may not arrive while the camera sleeps.** Neolink publishes
  `neolink/<camera>/status/motion` only while it is connected to the camera. Its README says the push
  notifications it used to hear a sleeping camera's PIR were removed when Google withdrew that API [6].
  With Neolink alone, a camera asleep between looks may therefore never report motion.
- **Other motion sources work.** `motion_topic` can point at any MQTT publisher, for example a
  Zigbee PIR sensor through Zigbee2MQTT (`{"occupancy": true}`) or an always-on Reolink hub bridged to
  MQTT. That makes motion the main trigger and the schedule a background check.
- **No battery-aware back-off yet.** Neolink can publish `battery_level`, but cvkit does not slow the
  schedule when the battery is low.
- **Not yet tested on a real battery camera.** The wake loop, the MQTT listener and the console were
  tested against a looping file and a test MQTT broker, not against an Argus behind Neolink.
- **Neolink details checked in its source (0.6.3-rc.3):** it serves `/<name>/subStream` (also `/<name>/sub`);
  its Docker image runs `neolink rtsp` unless `NEO_LINK_MODE=mqtt-rtsp` is set, and `rtsp` alone publishes
  nothing over MQTT (the examples set it); it publishes `status/motion` retained, so cvkit ignores retained
  messages (otherwise every reconnect would replay an old "on" and wake the camera); and a battery camera is
  found over UDP only by its `uid`, by broadcast on the local segment and by unicast to `address` if set.
- **Run the bridge on the camera's own network segment.** In a test with an Argus-type camera on a routed
  VLAN, Neolink's unicast discovery to `address` reached the camera (UDP 2015 accepted, 2018 refused) but
  the camera never answered: not from a Kubernetes pod network (whose masquerade also rewrites the UDP
  source port Neolink advertises) and not from the node itself with hostNetwork. Broadcast discovery doesn't
  cross a router either. Put Neolink on a host, or a node interface, in the camera's VLAN; or use
  `discovery = "relay"`, which goes through Reolink's servers.
- **`discovery = "relay"` works from a pod network** with only the camera's `uid` and outbound UDP: in the
  same test it found the camera through Reolink's relay in about 3 s (Neolink tries local, remote and map
  first; with `address` set, local takes no extra time). The stream then passes through Reolink's relay
  server, so expect more latency and count the bandwidth. `"cellular"` is the same without the local tries.
- **A refused login is final in Neolink** ("Login credentials were not accepted"): it stops trying that
  camera rather than retrying, so a wrong password costs one attempt, not a lockout. Restarting the
  container tries again.
- **The camera login is the device's own** (usually `admin` and the password set in the app), not the
  Reolink cloud account's email and password.
- **Unverified:** the energy figures above.

Sources:
[1] https://reolink.com/product/argus-3-pro/ ·
[2] https://reolink.com/gb/product/argus-4-pro/ ·
[3] https://support.reolink.com/hc/en-us/articles/900000421243 (battery life table, solar panel sun hours) ·
[4] https://support.reolink.com/hc/en-us/articles/12962352122777-Getting-Started-with-Reolink-Solar-Panel ·
[5] https://reolink.com/blog/how-much-sunlight-does-an-outdoor-solar-security-camera-need/ ·
[6] https://github.com/QuantumEntangledAndy/neolink (README: `idle_disconnect`, MQTT topics, push notifications)

## Signing and notarisation (not done yet)

No signing certificates exist for cvkit yet, so every artefact is unsigned. What each platform needs:

- **macOS:** an Apple Developer Program membership (US$99 a year) for a **Developer ID Application**
  certificate. Every Mach-O file in the bundle (Python, the GStreamer and ONNX Runtime libraries,
  nats-server, the inspector) must be signed with the hardened runtime, then the archive submitted with
  `xcrun notarytool` and stapled. A notarised build needs a `.pkg` or `.dmg` (a stapled ticket can't be
  attached to a `.tar.gz`). The hardened runtime may need `com.apple.security.cs.disable-library-validation`,
  because Python loads libraries that other teams signed.
- **Windows:** a code-signing certificate (an OV certificate on a hardware token, or Azure Trusted
  Signing) to `signtool sign` the `.exe` and `.dll` files and an installer. SmartScreen reputation builds
  up over downloads; an EV certificate no longer skips it.
- **Debian package:** sign `SHA256SUMS` with a project GPG key, or publish an apt repository with a
  signed `Release` file so `apt` checks it.
- **Container image:** sign it with `cosign` when it is pushed to a registry.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `environment variable CAMERA_PASS is not set` | The Secret or environment file isn't passed in (`-e`, `envFrom`, `EnvironmentFile`). |
| `discover: no confirmed stream ... : <addresses>` | Wrong credentials, or the device isn't a camera. Check one with `ffprobe rtsp://...`. |
| `no cameras` at start | Discovery found nothing. Check the `cidrs`, and that TCP 554 is reachable from the pod or host. |
| Memory climbs steadily (tens of MB a minute) | An image older than b699c28 (the motion-vector decoder leaked). Rebuild, or set `[mv] enabled = false`. |
| A camera stays `"state": "reconnecting"` | The camera refused the stream (session limit, wrong path) or the network dropped. |
| `slot_waits` keeps rising | The detector can't keep up. Use a smaller model, more CPU or more `slots`. |
| A battery camera shows `unreachable` | Three looks in a row got no picture: the bridge is down, the camera is out of Wi-Fi range or its battery is flat. Check the Neolink log; the camera's next look backs off to at most an hour. |
| A battery camera never wakes on motion | Neolink only publishes motion while connected to the camera (see the limits under "Battery and solar cameras"), or `[mqtt]` is missing (cvkit-detect logs a warning at start). |
