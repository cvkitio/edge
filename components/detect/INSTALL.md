# Installing cvkit-detect

cvkit-detect watches IP cameras and reports people, vehicles and animals as events on a NATS JetStream
server. It reads each camera's compressed stream all the time (no decoding) and only decodes and runs
the detector when a camera's frames say something moved. Pick the section for your machine.

| Machine | Download | Detector | Section |
|---|---|---|---|
| Raspberry Pi 5 + Hailo-8L / Hailo-8 AI HAT | `cvkit-detect_<version>_arm64.deb` | Hailo (YOLOv8s) | [Raspberry Pi](#raspberry-pi-5--hailo) |
| Any Linux PC or NAS, x86-64 or arm64 | `cvkit-detect-<version>-docker-<amd64\|arm64>.tar.gz` + `compose.yaml` | ONNX Runtime, CPU | [Docker](#linux-docker) |
| A Kubernetes cluster | the Docker image | ONNX Runtime, CPU | [Kubernetes](#kubernetes) |
| Mac (Apple silicon) | `cvkit-detect-<version>-macos-arm64.tar.gz` | ONNX Runtime + CoreML (Neural Engine) | [macOS](#macos) |
| Windows 10/11 x64 | `cvkit-detect-<version>-windows-x64.zip` | ONNX Runtime, DirectML or CPU | [Windows](#windows) |

Downloads are on the project's [GitHub releases](https://github.com/cvkitio/edge/releases) page, with a
`SHA256SUMS` file. Check what you downloaded before running it:
`sha256sum -c SHA256SUMS --ignore-missing` (Linux), `shasum -a 256 -c SHA256SUMS --ignore-missing`
(macOS), or `Get-FileHash <file>` (Windows) and compare. Every download runs a first-time setup that
finds your cameras (see below), asks for their username and password, stores them only on that machine,
and then shows detections as they happen plus a one-line summary every 30 s. `demo` runs the bundled
sample video, so you can see detections before setting up any camera. How the artefacts are built and
tested: [release/build.sh](../../release/build.sh).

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

Needs Docker on an x86-64 or arm64 machine with at least 2 free cores. Download
`cvkit-detect-<version>-docker-<arch>.tar.gz` (amd64 for most PCs and NAS boxes, arm64 for ARM boards)
and `compose.yaml`, then:

```sh
docker load -i cvkit-detect-<version>-docker-amd64.tar.gz      # gives cvkit-detect:<version>
docker tag cvkit-detect:<version> cvkit-detect:latest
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
