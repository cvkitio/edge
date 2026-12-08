# Adding a site

This runbook adds a second (or third, ...) site to a cvkit hub, so that one console shows every site's cameras,
events and alerts. It assumes no earlier knowledge of the set-up. Every step ends with a check: don't move on until
the check gives the expected output.

Names in this document are placeholders. Replace them with your own:

| Placeholder | Means |
|---|---|
| `site-b` | the new site's name. Letters, digits, `-` and `_`; it becomes part of NATS subjects |
| `site-b-edge` | the name of the new site's edge box (it appears in heartbeats) |
| `hub.example:7422` | the hub's leaf-node address, as the new site's edge box can reach it |
| `10.0.20.0/24` | the new site's camera subnet |
| `<vault>`, `<hub leaf item>`, `<camera item>` | 1Password vault and items |
| `cvkit` | the hub's Kubernetes namespace |
| `<tag>` | a cvkit-detect release, e.g. `0.2.0`: the tags are listed at https://github.com/orgs/cvkitio/packages/container/package/cvkit-detect. Pin one in production rather than `latest`, so every site runs the version you tested |

Contents:

1. [How it fits together](#1-how-it-fits-together)
2. [Prerequisites](#2-prerequisites)
3. [Choose option a or option b](#3-choose-option-a-or-option-b)
4. [Prepare the hub (once)](#4-prepare-the-hub-once)
5. [Prepare the cameras](#5-prepare-the-cameras)
6. [Option b: install the edge box](#6-option-b-install-the-edge-box)
7. [Option a: a detector beside the hub's](#7-option-a-a-detector-beside-the-hubs)
8. [Connect the site on the hub](#8-connect-the-site-on-the-hub)
9. [Check it end to end](#9-check-it-end-to-end)
10. [Doing it from the Admin tab](#10-doing-it-from-the-admin-tab)
11. [Removing a site](#11-removing-a-site)
12. [Troubleshooting](#12-troubleshooting)
13. [Try it on one machine first](#13-try-it-on-one-machine-first)
14. [Setting up Google and Microsoft sign-in](#14-setting-up-google-and-microsoft-sign-in)
15. [Choosing what counts as a detection](#15-choosing-what-counts-as-a-detection)

## 1. How it fits together

```
 site-b (its own box)                                         hub
 cameras ─RTSP─▶ cvkit-detect ─▶ NATS (domain site-b)  ─leaf─▶ NATS (domain hub) ◀─ cvkit-detect (hub's own site)
                                 stream EDGE_DETECT      7422   stream DETECT, sourcing:
                                                                  EDGE_DETECT (local)
                                                                  EDGE_DETECT from $JS.site-b.API
                                                                ▲             ▲
                                                          cvkit-verify   cvkit-console
                                                          source_stream  detect_stream = "DETECT",
                                                          = "DETECT"     sites = [...] + KV cvkit_sites
```

- The **hub** runs cvkit-detect with its own NATS server (JetStream domain `hub`), a console and a verifier. Its
  NATS has a leaf-node listener on port 7422 that other sites dial into.
- Each **extra site** writes its events to the stream `EDGE_DETECT`. The hub's stream `DETECT` *sources* each
  site's `EDGE_DETECT`, so events are first stored at the site and then copied to the hub. If the link drops,
  nothing is lost: the hub catches up when the link returns.
- The **console** shows the sites in its config's `sites` list plus the sites added in its Admin tab (NATS KV
  bucket `cvkit_sites`). A site is in the site picker as soon as it's on that list, before its first event.

## 2. Prerequisites

- A working hub: cvkit-detect with NATS, cvkit-console and cvkit-verify, on Kubernetes (see
  `components/detect/INSTALL.md` "Kubernetes" and `components/verify/README.md`).
- The `nats` CLI somewhere that can reach the hub's NATS (for example `kubectl -n cvkit port-forward` plus
  `NATS_URL=nats://127.0.0.1:4222`, or the `natsio/nats-box` image). Check: `nats --js-domain hub stream ls`
  lists `DETECT`.
- `kubectl` access to the hub cluster.
- 1Password with the `op` CLI signed in, holding the hub's leaf password and the new site's camera login.
- For option b: an edge box at the new site. Any x86-64 or arm64 Linux machine with Docker works for the CPU
  detector (YOLOX-tiny: about 29 fps on one older Xeon, so a handful of cameras); a Raspberry Pi 5 with an AI HAT
  for the Hailo. It needs outbound TCP to `hub.example:7422` and RTSP (554) and HTTP (80) to the cameras.
- The cameras' login: one account that works on every camera at the site.

## 3. Choose option a or option b

| | Option a: beside the hub's detector | Option b: its own edge box |
|---|---|---|
| Use when | the hub's network can reach the new site's cameras (same LAN, or a routed VPN) | the cameras are only reachable from the site |
| Runs | another cvkit-detect on the hub cluster, with `site = "site-b"`, connected to the hub's NATS | cvkit-detect in Docker (or on a Pi with Hailo) at the site, with its own NATS, linked to the hub |
| Hub changes | none to `DETECT` (it writes into the hub's own `EDGE_DETECT`); add the site to the console's list | `DETECT` sources `$JS.site-b.API`; add the site to the console's list |
| Video crosses the link | yes, every camera's stream all the time | no: only events and snapshots |

If you aren't sure, choose option b: it keeps the video at the site.

## 4. Prepare the hub (once)

Skip any part that's already done. Check each part with the command after it.

### 4.1 The leaf password, in 1Password and a Secret

Create a 1Password item (for example `cvkit hub leaf`) with a long random password. Then make the Kubernetes
Secret from it, without the value passing through your terminal:

```sh
kubectl -n cvkit create secret generic nats-leaf \
  --from-literal=NATS_LEAF_PASSWORD="$(op read 'op://<vault>/<hub leaf item>/password')"
```

Check: `kubectl -n cvkit get secret nats-leaf -o jsonpath='{.data.NATS_LEAF_PASSWORD}' | wc -c` prints a number
greater than 1 (the length, not the password).

### 4.2 The leaf listener

The hub's cvkit-detect runs its NATS with a config file. Add a `nats.conf` key to its ConfigMap:

```
server_name: "cvkit-hub"
http_port: 8222                       # monitoring: the console's Health and Admin tabs read /leafz
jetstream { domain: "hub" }
leafnodes {
  port: 7422
  authorization { user: leaf, password: $NATS_LEAF_PASSWORD }
}
```

and in the Deployment's container:

```yaml
env:
  - {name: NATS_ARGS, value: "-c /config/nats.conf"}
  - {name: NATS_LEAF_PASSWORD, valueFrom: {secretKeyRef: {name: nats-leaf, key: NATS_LEAF_PASSWORD}}}
ports:
  - {name: leaf, containerPort: 7422}
  - {name: monitor, containerPort: 8222}
```

Expose the listener to the sites with a LoadBalancer Service (or a NodePort, or your ingress's TCP route):

```yaml
apiVersion: v1
kind: Service
metadata: {name: cvkit-hub-leaf, namespace: cvkit}
spec:
  type: LoadBalancer
  selector: {app: cvkit-detect}
  ports: [{name: leaf, port: 7422, targetPort: 7422}]
```

Allow only the sites' public addresses to reach 7422 if you can (firewall or `loadBalancerSourceRanges`).

Check:

```sh
kubectl -n cvkit get svc cvkit-hub-leaf            # EXTERNAL-IP is set
nc -vz hub.example 7422                            # from outside: "succeeded" / "open"
kubectl -n cvkit exec deploy/cvkit-detect -- wget -qO- 127.0.0.1:8222/leafz   # {"leafs": [], ...}
```

### 4.3 The DETECT stream

`DETECT` must source the hub's own `EDGE_DETECT` (if the hub runs a detector) plus one source per linked site.
Create it, or set its sources, with `components/detect/deploy/hub-streams.sh`. It replaces the source list, so
list every linked site's domain each time:

```sh
nats --js-domain hub stream info DETECT -j | jq -c '.config.sources'   # what it sources now
sh components/detect/deploy/hub-streams.sh --local                     # just the hub's own detector, for now
```

If DETECT doesn't exist yet, the first command fails with `could not pick a Stream to operate on: ...`
(nothing to worry about: the second creates it).

Check: `nats --js-domain hub stream info DETECT` shows `Sources: EDGE_DETECT` and a growing message count.

### 4.4 Console and verifier config

In the hub's config (ConfigMap `cvkit-verify`, file `config.toml`):

```toml
source_stream = "DETECT"          # cvkit-verify reads every site's events from here

[console]
detect_stream = "DETECT"
nats_monitor = "http://cvkit-detect-nats.cvkit-detect:8222"   # the hub NATS's monitor port (Service)
sites = ["site-a"]                # the sites you know now; the Admin tab adds the rest without a restart
hub_leaf = "hub.example:7422"     # what the Admin tab's Add site form puts in a new site's leaf.env
```

`sites` is a filter as well as a list: a console with a list shows only those sites (and the ones added in the
Admin tab). Leave it out to show every site that sends anything.

A linked site set up by hand is recognised by its JetStream domain: when DETECT sources `$JS.site-b.API`, the
console takes `site-b` to be that site's domain, so the Admin tab shows its leaf link and the labels editor
(section 15) reaches its edge box. If a site's domain differs from its name, say so with a `[[console.edge]]`
table (it also adds the edge box's own streams to the Storage tab):

```toml
[[console.edge]]
name = "site-b-edge"           # as shown in Storage and Admin
site = "site-b"
domain = "siteb"               # the edge box's nats.conf jetstream domain
streams = ["EDGE_DETECT"]      # its streams to list under Storage
```

Apply and restart: `kubectl -n cvkit rollout restart deploy/cvkit-console deploy/cvkit-verify`.

Check: open the console. The Admin tab (owner only) lists `site-a`, and Health shows the leaf table (empty).

## 5. Prepare the cameras

Do this for every camera at the new site before installing the edge box. Use a laptop on the camera network.

**Avoid lockouts.** Hikvision cameras lock an account for 30 minutes after a few wrong passwords, and Axis cameras
slow down. Try each camera **once**. If you get `401 Unauthorized`, stop and find out why; don't retry in a loop.

Keep the login off the command line (where `ps` and shell history can see it): load it into the environment from
1Password and hand it to curl through a config read from a pipe:

```sh
export CAMERA_USER=$(op read 'op://<vault>/<camera item>/username')
export CAMERA_PASS=$(op read 'op://<vault>/<camera item>/password')
cam() { curl -sS --digest -K <(printf 'user = "%s:%s"\n' "$CAMERA_USER" "$CAMERA_PASS") "$@"; }
```

### 5.1 Activation and the password

New Hikvision cameras are *inactive* and have no password. Activate each one with Hikvision's SADP tool or its
web page, setting the site's camera password from 1Password. Axis cameras ask for a root password on their first
web page; use the same login.

To change an existing Hikvision password over ISAPI, the PUT must also carry the **current** password as
`loginPassword`, or the camera refuses it:

```sh
cam -X PUT "http://10.0.20.11/ISAPI/Security/users/1" -H 'Content-Type: application/xml' --data-binary @- <<EOF
<User><id>1</id><userName>$CAMERA_USER</userName><password>$NEW_PASS</password>
<loginPassword>$CAMERA_PASS</loginPassword></User>
EOF
```

Expected: `<statusCode>1</statusCode>` (`OK`). Then update the 1Password item before doing the next camera.

### 5.2 Time zone and NTP

Events carry the camera's time in their snapshots; a camera on the wrong time makes the console's timeline lie.
On Hikvision, read the time settings, change only the time zone and mode, and write them back:

```sh
cam "http://10.0.20.11/ISAPI/System/time" > time.xml
# edit time.xml: <timeMode>NTP</timeMode> and the zone, e.g. Australia/Hobart:
#   <timeZone>CST-10:00:00DST01:00:00,M10.1.0/02:00:00,M4.1.0/03:00:00</timeZone>
cam -X PUT "http://10.0.20.11/ISAPI/System/time" -H 'Content-Type: application/xml' --data-binary @time.xml
cam "http://10.0.20.11/ISAPI/System/time/ntpServers/1" > ntp.xml   # set <hostName> or <ipAddress>, then PUT it back
```

The daylight-saving part must be written `DST01:00:00` (with the hours, minutes and seconds); `DST` alone or
`DST1` is refused or silently ignored. Check: `cam "http://10.0.20.11/ISAPI/System/time" | grep localTime` shows
the local time within a few seconds.

On Axis, set the time zone and NTP server on the camera's web page (System > Date and time).

### 5.3 Titles

Give each camera a title that people at the site recognise ("Gate", "Workshop north"). On Hikvision it is the
channel name: GET `http://10.0.20.11/ISAPI/System/Video/inputs/channels/1`, change `<name>`, PUT it back. The
console can also give cameras friendly names later (Cameras tab, Rename) without touching the camera.

### 5.4 The sub-stream

cvkit-detect reads each camera's small sub-stream. Set it to H.264 or H.265, about 640-1024 pixels wide, 10 fps,
with a keyframe every second (I-frame interval = fps). Hikvision: Configuration > Video > Sub Stream. Axis: the
stream profile, or `?videocodec=h264&resolution=1024x768&fps=10&videokeyframeinterval=10` in the URL.

Check, from the laptop (no password typed: it comes from the environment):

```sh
ffprobe -v error -rtsp_transport tcp -show_entries stream=codec_name,width,height,avg_frame_rate \
  "rtsp://$CAMERA_USER:$CAMERA_PASS@10.0.20.11:554/Streaming/Channels/102"
```

Expected: `codec_name=h264` (or `hevc`), the width and height you set, `avg_frame_rate=10/1`.

## 6. Option b: install the edge box

The console's Admin tab writes the files below for you, filled in (section 10). This section is what they mean.

### 6.1 Docker from the distribution's packages

```sh
sudo apt update && sudo apt install -y docker.io     # Debian, Ubuntu, Raspberry Pi OS
sudo systemctl enable --now docker
sudo docker run --rm hello-world | grep 'Hello from Docker'
```

### 6.2 Folders and secret files

```sh
sudo install -d -m 755 /etc/cvkit && sudo install -d -m 750 /var/lib/cvkit
umask 077
LEAF_PW=$(op read "op://<vault>/<hub leaf item>/password")
printf 'LEAF_URL=nats-leaf://leaf:%s@hub.example:7422\n' "$LEAF_PW" | sudo tee /etc/cvkit/leaf.env >/dev/null
unset LEAF_PW
printf 'CAMERA_USER=%s\nCAMERA_PASS=%s\n' \
  "$(op read "op://<vault>/<camera item>/username")" "$(op read "op://<vault>/<camera item>/password")" \
  | sudo tee /etc/cvkit/cameras.env >/dev/null
sudo chmod 600 /etc/cvkit/*.env
```

If the password has characters such as `@ : / ?` in it, URL-encode them in `LEAF_URL` (`@` is `%40`). No `op` on
the edge box: make the two files on a machine that has it, copy them with `scp`, then `chmod 600` them.

Check: `sudo ls -l /etc/cvkit` shows `-rw------- root root` for `cameras.env` and `leaf.env`.

### 6.3 /etc/cvkit/nats.conf

```
server_name: "cvkit-site-b"
jetstream { domain: "site-b" }
leafnodes {
  remotes [{
    urls: [$LEAF_URL]
    deny_imports: ["events.>", "snapshots.>"]
    deny_exports: ["events.>", "snapshots.>"]
  }]
}
```

- `domain` must be unique across all sites: the hub reaches this box's streams as `$JS.site-b.API`.
- `$LEAF_URL` is read from the environment (leaf.env), so the password is never in this file.
- The deny lists keep events from also crossing the link live: they reach the hub through `DETECT`'s source,
  which is durable. Heartbeats, stills and clip requests still cross.
- `server_name` is how the hub's monitor (and the Admin tab) recognises this box's link.

### 6.4 /etc/cvkit/detect.toml

```toml
site = "site-b"
edge = "site-b-edge"

[nats]
url = "nats://127.0.0.1:4222"        # this box's NATS (in the container)
embedded = false

[model]
backend = "onnx"
onnx_model = "/opt/cvkit/models/yolox_tiny.onnx"
onnx_format = "yolox"
onnx_providers = ["CPU"]
slots = 2

[gate]
mode = "on"

[clips]
dir = "/data/clips"

[events]
labels = ["person", "car", "truck"]
min_confidence = 0.5

[discover]                           # find Hikvision and Axis cameras here at every start
cidrs = ["10.0.20.0/24"]
onvif = false
fps = 10
```

Instead of `[discover]` you can list cameras, keeping the login as placeholders that cvkit-detect fills in from
cameras.env:

```toml
[[camera]]
name = "gate"
url = "rtsp://${CAMERA_USER}:${CAMERA_PASS}@10.0.20.11/Streaming/Channels/102"
fps = 10
```

For a Pi with a Hailo, use `backend = "hailo"` and `hef = "/usr/share/hailo-models/yolov8s_h8l.hef"`, and install
with `components/detect/INSTALL.md` ("Raspberry Pi 5 + Hailo") instead of Docker; the same nats.conf is its
nats-server config, with `EnvironmentFile=/etc/cvkit/leaf.env` added to the nats-server unit.

### 6.5 Run it

```sh
sudo docker run -d --name cvkit-detect --restart unless-stopped --network host \
  -v /etc/cvkit:/config:ro -v /var/lib/cvkit:/data \
  --env-file /etc/cvkit/cameras.env --env-file /etc/cvkit/leaf.env \
  -e NATS_ARGS="-c /config/nats.conf" \
  ghcr.io/cvkitio/cvkit-detect:<tag>
```

`<tag>` is a release from https://github.com/orgs/cvkitio/packages/container/package/cvkit-detect, for example
`0.2.0`. Use the same pinned tag at every site (set `[console] detect_image` on the hub so the Admin tab's
generated command has it).

The container's NATS listens on port 4222 of the box with no password (it is how local tools reach it). Block
4222 from the site network if anything untrusted is on it, for example `sudo ufw deny 4222/tcp`.

Check (within a minute):

```sh
sudo docker logs cvkit-detect 2>&1 | grep -i 'leafnode connection created'   # the link to the hub is up
sudo docker logs cvkit-detect 2>&1 | grep -E 'summary: [0-9]+/[0-9]+ camera'  # e.g. "summary: 4/4 camera(s) playing"
```

## 7. Option a: a detector beside the hub's

Run a second cvkit-detect on the hub cluster, like the hub's own (`components/detect/deploy/k8s/cvkit-detect.yaml`)
but with its own ConfigMap, its own cameras Secret, and no NATS of its own:

```toml
site = "site-b"
edge = "site-b-edge"

[nats]
url = "nats://cvkit-detect-nats.cvkit-detect:4222"   # the hub's NATS
embedded = false
```

(plus `[model]`, `[gate]`, `[events]` and `[discover]` or `[[camera]]` as in 6.4). It writes into the hub's
`EDGE_DETECT`, which `DETECT` already sources, so section 8 is only the console's site list.

Check: `kubectl -n cvkit-detect logs deploy/<its name> | grep summary` shows its cameras playing.

## 8. Connect the site on the hub

Two changes, both done by the Admin tab's **Add to the hub** button (section 10). By hand:

1. Option b only: add the site's source to `DETECT`, keeping the existing ones:

   ```sh
   # the domains DETECT sources now, bare (hub-streams.sh wants names like site-a, not $JS.site-a.API)
   nats --js-domain hub stream info DETECT -j \
     | jq -r '.config.sources[].external.api // empty | capture("^\\$JS\\.(?<d>[^.]+)\\.API$").d'
   sh components/detect/deploy/hub-streams.sh --local <those domains> site-b
   ```

2. Add `"site-b"` to `[console] sites` and restart the console, or add it in the Admin tab (no restart). If the
   site's domain isn't its name, add a `[[console.edge]]` table too (section 4.4).

Check: `nats --js-domain hub stream info DETECT -j | jq '.sources[] | {name, external, lag, active}'` lists
`$JS.site-b.API` with `lag` 0 and `active` (nanoseconds since the hub last heard from it) under a few seconds.

## 9. Check it end to end

| What | Command | Expected |
|---|---|---|
| The link | `kubectl -n cvkit exec deploy/cvkit-detect -- wget -qO- 127.0.0.1:8222/leafz` | a leaf with `"name": "cvkit-site-b"` |
| Heartbeats | `nats sub 'edge.status.site-b.>' --count 1` | one JSON message within 30 s, listing the site's cameras |
| The site's stream | `nats --js-domain site-b stream info EDGE_DETECT` | answers (over the link), message count growing |
| Copied to the hub | `nats --js-domain hub stream subjects DETECT 'events.detect.site-b.>'` | one subject per camera that has had an event |
| The console | Admin tab | site-b: leaf **linked**, cameras **playing**, a last event time |
| The picker | the site menu at the top right | lists site-b (the menu shows once there are two sites) |

Walk in front of a camera: within seconds an event appears on the Events tab with site-b selected.

## 10. Doing it from the Admin tab

The Admin tab is for owners (see section 14 for who is an owner). Other roles don't see it and get 403 from its API.

1. **Sites table:** every site with its edge boxes, leaf link (from the hub's NATS monitor if `nats_monitor` is
   set, otherwise from when `DETECT` last heard from the site), each camera's state from the edge's heartbeat,
   and the last event.
2. **Add a site:** fill in the site name, how it connects (option a or b), the JetStream domain (default: the
   name), the hub's leaf address, the camera subnet or a camera list, the model and the labels.
   - **Show the files** gives the secret-file commands, detect.toml, nats.conf, the `docker run` line, the
     checks and the hub-side commands, each with a Copy button. Camera URLs with a password in them are refused:
     the login belongs in cameras.env.
   - **Add to the hub** does section 8: it adds the `$JS.<domain>.API` source to `DETECT` (creating `DETECT` if
     there isn't one) and adds the site to the KV site list. Other consoles on the same hub pick it up within 15 s.
3. Then do sections 5, 6.1-6.5 at the site with the copied files, and the checks in section 9.

## 11. Removing a site

In the Admin tab, **Remove** on the site's row asks for confirmation on the page. It takes the site off the KV
list and, if ticked, removes its source from `DETECT` (events already copied stay until they age out). Sites in
the config's `sites` list can't be removed there: edit the config. Then stop the edge box:
`sudo docker rm -f cvkit-detect`.

## 12. Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| No `Leafnode connection created` in the edge's log | 7422 blocked, wrong host, or wrong password | `nc -vz hub.example 7422` from the edge box; the hub's log (`kubectl -n cvkit logs deploy/cvkit-detect \| grep -i leaf`) says `authorization violation` for a bad password |
| `authorization violation` | leaf.env password differs from the hub Secret, or has unencoded `@`/`:` | recreate leaf.env from 1Password (6.2); URL-encode special characters |
| Link up, but `--js-domain site-b` times out | domain in nats.conf differs from the source's, or two sites share a domain | `grep domain /etc/cvkit/nats.conf`; domains must be unique |
| Link up, `DETECT` source `lag` grows | the hub can't keep up, or `DETECT` is full | `nats --js-domain hub stream info DETECT`: check bytes against `max_bytes` |
| Heartbeats arrive but no events | the gate never opens, or labels exclude what's there | `sudo docker logs cvkit-detect \| grep summary`; walk in front of a camera |
| Camera `stopped` / `error` | wrong path or login, or the camera locked the account | test with ffprobe (5.4) once; wait 30 minutes after a Hikvision lockout |
| Discovery finds no cameras | ONVIF off and wrong subnet, or the login fails on every camera | `sudo docker run --rm --network host --env-file /etc/cvkit/cameras.env ghcr.io/cvkitio/cvkit-detect:<tag> discover --cidr 10.0.20.0/24` (`<tag>`: see the table at the top) |
| Discovery says `no confirmed stream` for Hikvision or Dahua cameras that ffprobe plays | a discovery bug, fixed in PR #23 | until an image with the fix is released, list the cameras as `[[camera]]` blocks (6.4) |
| Leaf connected (in `/leafz` and the edge's log), but `--js-domain site-b` requests time out in both directions | after rapid reconnects, one leaf connection came up with no subject interest | from the hub: `nats req '$JS.site-b.API.INFO' ''`; on the edge box: `nats -s nats://127.0.0.1:4222 req '$JS.hub.API.INFO' ''`. If both time out, restart the edge container (`sudo docker restart cvkit-detect`) so the link reconnects cleanly |
| A container memory limit (`docker run --memory`) has no effect on a Raspberry Pi | Raspberry Pi OS boots without the memory cgroup | add `cgroup_enable=memory` to `/boot/firmware/cmdline.txt` (same line) and reboot; `docker info` then stops warning `No memory limit support` |
| Site not in the picker | not on the site list, or the console's `sites` filter excludes it | add it in the Admin tab; the picker needs two or more sites |
| Admin tab missing | not an owner, or limited to some sites | section 14 |
| Admin: leaf "unknown" | no monitor configured and the site never sent anything | set `nats_monitor`, or wait for the first heartbeat |
| Hikvision time zone change ignored | DST field written as `DST` or `DST1` | write `DST01:00:00` (5.2) |
| Hikvision password change refused | the PUT lacks `loginPassword` | include the current password as `loginPassword` (5.1) |

## 13. Try it on one machine first

`components/verify/deploy/multisite-test/` runs a hub and a linked second site on one machine with Docker, with
a looped test clip as the camera, so you can walk through this runbook without real cameras or a cluster:

```sh
docker build -f components/detect/docker/Dockerfile -t cvkit-detect components/    # once, from the repo root
DETECT_IMAGE=cvkit-detect components/verify/deploy/multisite-test/run.sh up
```

It makes a throwaway leaf password in mode-600 files, starts the hub (cvkit-detect for `site-a` with the leaf
listener), the console and a mediamtx stream server, creates `DETECT` with `hub-streams.sh --local`, then adds
`site-b` through the console's Admin API (it writes the generated detect.toml and nats.conf to
`.work/site-b/` and presses Add), starts site-b's cvkit-detect as a leaf node, and runs the checks from section
9. The console is at http://127.0.0.1:28480/#admin. Run the runbook's `nats` commands with
`docker compose -f components/verify/deploy/multisite-test/compose.yml run --rm nats nats ...`, and the hub
script the same way (the repo's `components/detect/deploy` is mounted at `/deploy`):
`docker compose -f components/verify/deploy/multisite-test/compose.yml run --rm nats sh /deploy/hub-streams.sh --local site-b`.
`run.sh down` removes everything.

### 13.1 Walking through it by hand

`run.sh hub` starts only the hub side (stream server, the hub's detector with its leaf listener, the console,
and DETECT with the hub's own source) and stops, so you can do sections 6 and 8 (or the Admin tab) yourself.
What you need to know about the test hub:

| | |
|---|---|
| Leaf password | `components/verify/deploy/multisite-test/.work/hub.env` (`NATS_LEAF_PASSWORD`, mode 600): use it in your leaf.env instead of `op read` |
| Hub leaf address | `hub:7422` from containers on the test network, `127.0.0.1:7422` from the host (published, so 6.5's `--network host` line works) |
| Docker network | `cvkit-multisite-test_default`: run an edge container on it with `--network cvkit-multisite-test_default` instead of `--network host` to use `hub:7422` and the camera |
| Test camera | `rtsp://streams:8554/loop` on that network (no login): a `[[camera]]` block with `url = "rtsp://streams:8554/loop"` |
| Console | http://127.0.0.1:28480/ (owner, no sign-in) |

For example, an edge box for `site-c` from the files the Admin tab generates (with the camera list above), kept
in `/tmp/site-c`:

```sh
printf 'LEAF_URL=nats-leaf://leaf:%s@hub:7422\n' "$(sed -n 's/^NATS_LEAF_PASSWORD=//p' components/verify/deploy/multisite-test/.work/hub.env)" > /tmp/site-c/leaf.env
chmod 600 /tmp/site-c/leaf.env
docker run -d --name site-c --network cvkit-multisite-test_default -v /tmp/site-c:/config:ro \
  --env-file /tmp/site-c/leaf.env -e NATS_ARGS="-c /config/nats.conf" cvkit-detect
```

## 14. Setting up Google and Microsoft sign-in

A console can ask people to sign in with Google or Microsoft (work, school and personal accounts) instead of a
shared basic-auth login, which password managers can't fill. What each person may do comes from their verified
email in `[auth.users]`.

You need HTTPS: providers only accept `https://` redirect URIs (except for `localhost`), and the session cookie is
`Secure`. A site console on plain HTTP needs a TLS certificate first.

The redirect URIs are the console's address plus `auth/callback/<provider>`, for example
`https://console.example/auth/callback/google`. Under a path prefix they include it:
`https://console.example/cvkit/auth/callback/google`, with `base_url = "https://console.example/cvkit/"`.

### 14.1 Google

In the Google Cloud console (the API for this was retired, so it can't be scripted):

1. Pick or create a project, then open **Google Auth Platform**.
2. **Branding**: app name (for example "cvkit console"), a support email, and the console's domain under
   authorised domains.
3. **Audience**: *External* for accounts outside your Google Workspace (then **Publish app**, so it isn't limited
   to test users; the `openid email profile` scopes need no verification), or *Internal* for your Workspace only.
4. **Clients** > **Create client** > *Web application*. Name it, and add the redirect URI
   `https://console.example/auth/callback/google` under **Authorised redirect URIs**.
5. Copy the **client ID** and **client secret** into a new 1Password item (for example `cvkit console Google
   sign-in`). The secret is shown in full only now.

### 14.2 Microsoft (Entra ID)

With the Azure CLI (`az login` into the tenant that should own the app):

```sh
APP=$(az ad app create --display-name "cvkit console" --sign-in-audience AzureADMyOrg \
  --web-redirect-uris "https://console.example/auth/callback/microsoft" --query appId -o tsv)
# personal accounts need v2 tokens before the audience can include them
az ad app update --id "$APP" --set api.requestedAccessTokenVersion=2
az ad app update --id "$APP" --sign-in-audience AzureADandPersonalMicrosoftAccount
# the email claim, and the claim that says its domain is verified
az ad app update --id "$APP" --optional-claims \
  '{"idToken":[{"name":"email","essential":false},{"name":"xms_edov","essential":false}]}'
echo "client id: $APP"
az ad app credential reset --id "$APP" --display-name cvkit-console --years 1 --query password -o tsv
```

Put the client ID and the printed secret into a 1Password item (for example `cvkit console Microsoft sign-in`),
and note the secret's expiry date: it stops working after a year.

Supported account types: `AzureADandPersonalMicrosoftAccount` with `microsoft_tenant = "common"` takes work,
school and personal accounts. For your organisation only, keep `AzureADMyOrg` and set `microsoft_tenant` to your
tenant ID.

Microsoft doesn't verify the `email` of work and school accounts (a tenant admin can set any address), so the
console accepts it only from personal accounts, your own tenant (when `microsoft_tenant` names it), tenants
listed in `microsoft_trusted_tenants`, or when the token's `xms_edov` claim says the domain is verified.

### 14.3 The Secret

```sh
kubectl -n cvkit create secret generic cvkit-console-auth \
  --from-literal=CVKIT_SESSION_SECRET="$(op read 'op://<vault>/cvkit console session/password')" \
  --from-literal=CVKIT_GOOGLE_CLIENT_SECRET="$(op read 'op://<vault>/cvkit console Google sign-in/credential')" \
  --from-literal=CVKIT_MICROSOFT_CLIENT_SECRET="$(op read 'op://<vault>/cvkit console Microsoft sign-in/credential')"
```

The session secret is any 32 or more random characters (`openssl rand -base64 48`), kept in 1Password so that
re-creating the Secret doesn't sign everyone out. The console Deployments read this Secret (`envFrom`, optional).

### 14.4 The config

```toml
[auth]
mode = "oidc"
providers = ["google", "microsoft"]
base_url = "https://console.example/"
google_client_id = "<id>.apps.googleusercontent.com"
microsoft_client_id = "<application (client) id>"
microsoft_tenant = "common"
session_hours = 12

[auth.users]
"owner@example.com" = "owner"
"site-admin@example.com" = "owner"          # the site's administrator: everything, the Admin tab included
"*@example.com" = "reviewer"                 # everyone else at the domain: view and mark events
"guard@example.net" = { role = "viewer", sites = ["site-b"] }   # one site, read-only
```

Roles: `owner` (everything), `reviewer` (view, and mark events correct or false alarm), `viewer` (read-only).
A person limited to some sites sees only those, and has no Admin tab. Anyone not listed sees a "Not authorised"
page after signing in. The role comes from this table on every request, so removing someone takes effect when
the console restarts with the new config.

Then remove the basic-auth middleware from the console's IngressRoute (`deploy/k8s-site.yaml`) and restart the
console. Check: opening the console goes to a page with **Sign in with Google** and **Sign in with Microsoft**;
after signing in, the header shows your email and **Sign out**; `curl -s -o /dev/null -w '%{http_code}'
https://console.example/api/events` prints `401`.

### 14.5 Until then: basic auth

`[auth] mode = "basic"` keeps a proxy's basic-auth login working (Traefik's basicAuth with
`headerField: X-WebAuth-User`, as in `deploy/k8s-site.yaml`). That login is an owner by default, so a site's
admin login gets the Admin tab; `basic_role = "reviewer"` makes it review-only, and `[auth.users]` can give other
logins other roles (`"staff" = "reviewer"`). Requests that don't come through the proxy get the console's own
`role`. `mode = "none"` (the default) is for consoles with no login at all, such as the public read-only demo
(`role = "viewer"`) or one reachable only on a private network.

## 15. Choosing what counts as a detection

Which objects count as detections (person, car, dog and so on) is set per site, with optional per-camera lists,
from the Admin tab's **Detection labels** editor. A camera uses its own list, else its site's, else its edge box's
detect.toml `[events] labels` and `min_confidence`. For example, indoor pump rooms can report only `person` while
an outdoor yard camera on the same detector reports people and vehicles.

1. In the Admin tab, pick the site under **Detection labels**. The table shows the whole-site list and every
   camera's effective list, and where it comes from: *own list*, *the site's list* or *detect.toml*.
2. **Set own list** (or **Edit**) on a row: tick classes (the common ones first; **More classes** has the rest of
   the model's 80), optionally a minimum confidence, and **Save**. **Use the site's list** removes a camera's own
   list again.
3. The edge box applies it within seconds, without a restart, to tracks that start after the change. Until its
   next heartbeat (30 s) the row shows **applying**.

Where it's kept: NATS KV bucket `cvkit_labels` on **the server the site's detector uses**, with keys `<site>` and
`<site>.<camera>`. For a linked site (option b) that is the edge box's own NATS, so the box keeps its lists, and
applies them after a restart, while the link to the hub is down. The console writes them from the hub through the
site's JetStream domain (`$JS.<domain>.API` over the leaf link); while the link is down it says so and saves
nothing. For the hub's own detector and option a, it's the hub's bucket. Saves are refused if someone else saved
the same entry since you loaded it.

By hand (on the edge box, or from the hub with `--js-domain site-b`):

```sh
nats kv put cvkit_labels site-b '{"labels": ["person", "car", "truck", "bus"], "min_confidence": 0.5}'
nats kv put cvkit_labels site-b.pump-1 '{"labels": ["person"]}'
nats kv del cvkit_labels site-b.pump-1 -f        # back to the site's list
```

Check: the edge's log says `labels: site-b/pump-1 now person (min 0.50, from camera)`, and its heartbeat
(`nats sub 'edge.status.site-b.>' --count 1`) lists `"labels": ["person"], "labels_from": "camera"` for that
camera. Edge boxes running a cvkit-detect from before this feature ignore the bucket; the editor says so.
