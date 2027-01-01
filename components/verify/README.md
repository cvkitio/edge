# cvkit-verify (Tier 2)

Tier 2 of the cvkit pipeline runs on nas01 (k3s, namespace `cvkit`). It checks Tier 1 detections with a
vision model before anyone is alerted, and benchmarks vision models every month to choose the one it uses.

```
Tier 0  every frame, every camera   compressed-domain motion gate (edge Pi, no decode)
Tier 1  only while something moves  Hailo YOLO + tracker + movement filter (edge Pi)
Tier 2  only Tier 1 start events    vision model via OpenRouter (nas01)   <- this component
```

## What it does

1. A durable pull consumer (`verify`) on the hub's `DETECT` stream receives `events.detect.*` start events.
2. Events are collected for `batch_window_s` (4 s). Within a window, events from cameras in the same
   `groups` entry with the same label family become one check, using the highest-scoring snapshot.
   The three hall cameras at the first site see one worker as one check and one alert. A real verdict covers the
   rest of the group. A rejection covers only the event that was checked: the next one is checked too
   (up to `max_checks_per_group`), so a false box with a high score can't hide a real person.
3. The model gets the snapshot (with the detector's box drawn on it) and a zoomed crop of the box, and
   returns `{real, label, people, others, confidence, description}` (`cvkit_verify/vision.py`). `real` and
   `label` are about the box only; `others` counts what else is in the full frame by family, with short
   kinds (`{"animal": 2, "kinds": ["2 dogs"]}`), and the description covers the whole frame. The console
   shows it as "Also in view", its label filter finds those events too, and a rule with
   `include_others = true` also alerts on them (off by default, so a parked car never alerts by itself).
4. Every original event is published to `events.verified.<site>.<camera>` (schema `cvkit.verified.v1`,
   with `dedupe_of` pointing at the event that was checked). Both subjects are stored in the hub's
   `VERIFIED` stream.
5. When the verdict is real and an `[[alert]]` rule matches (label, cameras, local hours, confidence,
   per-group cooldown), it publishes `alerts.<site>.<camera>` (`cvkit.alert.v1`) and pushes to the
   configured sinks: Telegram photo, ntfy, or a webhook.

Failure behaviour: if the daily budget (`max_usd_day`) is used up, the API fails twice (the model, then
`fallback`), or the snapshot is missing, the event is published with `status = "unverified"`. Rules
with `unverified = true` (the default) still alert, so a real person is never silently dropped.

Cloud on/off (Hailo only): NATS KV `cvkit_verify.cloud` = `{"enabled": bool, "sample_pct": 0..100}`, set from the
console's Analytics tab and applied within 15 s. With the cloud off, the Hailo's detection decides: events are
published with `status = "hailo"` (`mode = "hailo"`), rules match on the Tier 1 label family and score (their
`min_confidence` then applies to the Hailo score), alerts say "(Hailo only)", and nothing is spent. `sample_pct` of
them are still sent to the model after the alert decision, only to measure the Hailo: the verdict is stored as
`shadow` on the event (republished with msg id `<event>:shadow`) and never changes an alert. Every verified event
carries `cost` (USD, as OpenRouter charged it) on the event that was sent; events deduped onto it carry 0.

## Model choice: the monthly benchmark

`evals/` follows the same pattern as Readiday's and helmwatch's evals:

- `evals/run.py` runs labelled cases through the candidate models in `evals/models.json` and scores
  each answer (0.7 verdict, 0.2 label, 0.1 people count). It reports recall on real detections,
  rejection of false alarms, cost per check (as charged by OpenRouter) and latency.
- The **value pick** is the cheapest model within 0.3 quality of the best, with recall of at least 95%,
  median latency of 8 s or less, and at least 98% valid JSON.
- The monthly run has two stages to stay within the eval key's $10 a month (`models.json` `screen` and
  `final`). Every candidate answers a fixed, stratified 100-case sample once. Then up to 8 models within
  0.5 quality of the best, with screen recall of at least 90% and a cost under $1 per 1,000 checks, answer
  every case 3 times, and the pick comes from that final stage. A single pass couldn't separate close models:
  two runs on the same day picked different ones. The budget is 90% of the key's remaining credit, capped at
  `max_usd`. The screen drops the priciest models to fit its half; the final cuts passes, then models.
- `evals/monthly.py` (CronJob `vision-benchmark`, 06:30 Hobart on the 1st of each month) runs the
  benchmark, keeps the record in `/srv/data/cvkit/verify/results/`, and publishes the full page with run
  history to `/srv/data/share/cvkitio/vision-benchmark/` (https://nas01.tail7d57a9.ts.net:8443/cvkitio/vision-benchmark/).
- It also writes the public report (`evals/report.py`) to `/srv/data/cvkit/verify/public/vision-benchmark/`:
  one folder per run with the results page, a method page showing every case (the frame with the
  detector's box, the crop sent with it, the truth and every model's verdict, label, people count,
  description, cost and time) and the case images, plus `manifest.json`. The site is not named and camera
  ids become letters. cvkitio/infra `site/publish.sh` (a daily systemd user timer on nas01, because the pod
  has no AWS credentials) builds cvkit.net from that folder: the run at
  https://cvkit.net/resources/reports/vision-benchmark/, the Resources index and the sitemap.
  It then writes the value pick to NATS KV `cvkit_verify.model`; the service reloads it within a minute.
  Before a run it checks the eval key's remaining credit and drops the most expensive candidates until
  the estimate fits in half of it. It notifies the admin sinks when the pick changes or a run fails.

The cases live outside the repo in `/srv/data/cvkit/verify/cases-v2/` (`cases.json`, `images/`,
`review.json`). There are 293 cases from four sources:

| Source | Real | False | What it adds |
|---|---|---|---|
| Industrial site (5 fisheye cameras) | 53 | 25 | the deployment itself; truth by hand. False cases are boxes drawn on ladders, extinguishers, a hi-vis vest |
| MEVA (CC BY 4.0) | 80 | 0 | another site: 24 surveillance cameras, indoor and outdoor, people and vehicles |
| ENA24 trail cameras (CDLA-Permissive) | 57 | 13 | infrared night and animals; animals the detector called a person |
| Open Images V7 (CC BY 2.0) | 26 | 39 | snow, fog, dark streets; statues, dolls, posters, screens the detector called a person |

For the datasets, every claim is real output of the live Tier 1 model on the Hailo, and truth comes from the
datasets' labels. Every case was then viewed by eye. 15 Open Images cases were excluded and 9 relabelled
(pictures of people marked as real, real animals marked as absent); `review.json` records each one with its
reason. How to rebuild the set is in `evals/datasets/README.md`.

A case looks like this:

```json
{"id": "real-03", "image": "images/real-03.jpg", "camera": "axis-81-2", "kind": "tier1",
 "claim": {"label": "person", "confidence": 0.59, "bbox": [0.59, 0.03, 0.62, 0.12]},
 "truth": {"real": true, "labels": ["person"], "people": 1}}
```

Run it by hand:

```sh
cd components/verify
OPENROUTER_API_KEY=... python -m evals.run --estimate
OPENROUTER_API_KEY=... python -m evals.run [--models a,b] [--limit 20] [--max-usd 1]
```

## Recorded verdicts for looped footage (`[vision_cache]`)

Off by default. For a demo that loops the same recordings (`demo/`), cvkit-verify can record each vision verdict
once and replay it on every later pass, so the demo shows real model answers (descriptions, "also in view", watch
phrases) and never calls a model (`cvkit_verify/replay.py`):

```toml
[vision_cache]
mode = "replay"                              # off | record | replay
object = "cvkit_vision_cache/cache.jsonl"    # NATS object store (reloaded when it changes), or path = "<file>.jsonl"
max_usd = 1.0                                # record: what the whole recording may cost
near = 0.30                                  # match score for a hit; loose = 0.55 also answers from the nearest one
```

- **Matching:** the events carry no playback position, and each pass samples slightly different frames, so a
  detection is matched to the nearest recording of the same camera, label family and prompt: box overlap, a 64-bit
  difference hash of the box and a 256-bit one of the frame.
- **Prompt key:** the system prompt plus the watch phrases asked on that camera. Change a rule's phrase and that
  camera's recordings stop matching. Rule answers are stored as the phrases seen, so renaming a rule keeps them.
- **Replay:** never calls the model; the service drops its API key in this mode. A miss is published as unverified
  (`no recorded verdict`). Replayed events and alerts carry `replayed` (match, distance, when recorded), cost 0,
  and the console shows a "replayed" tag.
- **Record:** answers from the recording first and calls the model only on a miss, so it is resumable, and stops at
  `max_usd` over the whole file.
- **Multi-box (#40):** this hooks the one-box path. With multi-box calls, each box would be looked up on its own
  and the call made only for the boxes that miss (and recorded per box from the call's per-event verdicts).

Also for such deployments: `rules_from_config = true` (the config's `[[alert]]` rules replace KV `rules` at every
start), `push = false` (alerts go to NATS only, whatever sink variables are set) and `out_max_age_s` (how long
VERIFIED keeps verdicts and alerts).

## Deploy

```sh
components/verify/deploy/deploy.sh          # build, import into k3s, apply k8s.yaml
TELEGRAM_REF=op://Automation/<item>/notesPlain TELEGRAM_CHAT_ID=<id> components/verify/deploy/deploy.sh
```

The image is built locally and imported into k3s (`imagePullPolicy: Never`). Secrets are set one field
at a time from `op read`, so a deploy never drops a field set earlier:

| Secret | Field | Used by |
|---|---|---|
| `cvkit-verify` | `OPENROUTER_API_KEY` | the service (OpenRouter key `cvkitio`, $10/month limit) |
| `cvkit-verify` | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `NTFY_URL`, `ALERT_WEBHOOK_URL` | alert sinks (all optional) |
| `cvkit-verify-eval` | `OPENROUTER_API_KEY` | the benchmark (key `cvkitio-eval`, $10/month limit), kept apart so a run can't use up the service's budget |

The site config (camera groups and alert rules) is the `cvkit-verify` ConfigMap in `deploy/k8s.yaml`.

## Watching it

```sh
nats --js-domain hub sub 'events.verified.>'     # every verdict
nats --js-domain hub sub 'alerts.>'              # alerts
nats sub verify.status                           # spend today, calls, kept/dropped, model in use
kubectl -n cvkit logs deploy/cvkit-verify -f
```

## Not built yet

- OpenRouter's `:batch` model variants cost half as much, but they only work through its batch API,
  not chat completions. They would suit a nightly pass that re-describes the day's events. The live
  path stays synchronous because alerts need answers in seconds.

## cvkit-console

A web app for people, next to the verifier (same image, Deployment `cvkit-console`, `cvkit_verify/console.py`):

- **Events**: every Tier 1 start event with its snapshot, the model's verdict and description, and the alert it
  raised, filterable by camera, verdict, label, review mark and day. Mark an event *false alarm* or *correct*
  with a note (NATS KV `cvkit_console`); marked events are the raw material for new benchmark cases.
- **Cameras**: a grid of every camera the edge boxes report in their heartbeats (`edge.status.>`), with a still
  refreshed every 5 s while the tab is open, streaming state, motion gate, fps and the latest event. Stills come
  from the edge on request (`edge.thumb.<site>.<camera>`, see components/detect): it decodes the camera's latest
  keyframe, so nothing is decoded while nobody is looking. Click a tile for a larger still every 2 s.
- **Analytics**: detections over time for a site (or all sites, or one camera), hourly or daily, split by what the
  cloud model decided; motion gate openings (Tier 0) as a separate chart; small multiples per camera on one scale;
  and a per-camera funnel: motion -> Hailo detections -> kept / rejected / not checked -> alerts -> review marks.
  Tier 0/1 counts come from the hub's DETECT stream (30 days), Tier 2 from VERIFIED.
- **Cloud cost and Hailo only**: the Analytics tab has the cloud on/off switch (with the sample percentage), model
  spend over time (total, per day, per 30 days at the current rate, per call, per alert, per false alarm caught,
  today against the daily cap from `verify.status`), and *Hailo alone vs with the cloud*: with the cloud on, real ÷
  checked is how often the Hailo alone would have been right; with it off, the sample checks and your review marks
  give the same figure, with a 95% interval and a split by Hailo label.
- **Zoom**: in an event, *Zoom into the box* crops the detection box and enlarges it 4x with Real-ESRGAN's compact
  model (realesr-general-x4v3, BSD-3-Clause; exported to ONNX at image build, `tools/export_sr.py`, run with
  onnxruntime on the CPU). It is for looking: super-resolution invents plausible detail. The snapshot it starts
  from is the 640 px Tier 1 frame, so very small boxes stay soft.
- **Sites**: every event carries `site`; the header's site picker filters every tab once there are two or more
  sites. It lists every configured site (the config's `sites` plus the Admin tab's, KV `cvkit_sites`), so a new
  site is there before its first event. Each `[[console.edge]]` names its `site`.
- **Admin** (owners only; hidden, and 403 from its API, for everyone else): every site with its edge boxes, leaf
  link (the hub's NATS monitor, or when DETECT last heard from the site), cameras and last event. *Add a site*
  generates the new edge box's detect.toml, nats.conf, `docker run` line and 1Password-to-file steps, and *Add to
  the hub* sources its `EDGE_DETECT` into DETECT and puts it on the site list without a restart. Sites can be
  removed (with an in-page confirmation). *Detection labels* edits what counts as a detection per site and per
  camera (KV `cvkit_labels` on the site's own NATS, through its JetStream domain); cvkit-detect applies it live and
  the table shows each camera's effective list and where it comes from. Runbook: [docs/deployment/adding-a-site.md](../../docs/deployment/adding-a-site.md);
  a one-machine test of it: `deploy/multisite-test/run.sh`.
- **Sign-in** (`[auth]`, `cvkit_verify/auth.py`): `mode = "oidc"` asks people to sign in with Google or Microsoft
  (code flow with PKCE, a signed HttpOnly session cookie) and gives each verified email a role, and optionally
  sites, from `[auth.users]`. `mode = "basic"` trusts a proxy's basic-auth login (owner by default), and
  `mode = "none"` (the default) has no sign-in. Setting up the two OAuth clients: section 14 of the runbook.
- **Watch rules**: add, edit, switch off or delete alert rules. They live in NATS KV `cvkit_verify.rules`,
  seeded once from the `[[alert]]` tables in the config; cvkit-verify reloads them within a minute. Saves are
  validated and refused if someone else saved in the meantime.
- **Storage**: every JetStream stream on the hub and on each edge box (through its JetStream domain), emd clip
  storage from each emd-agent's metrics, and nas01's data disk; growth per day, where streams level off, days
  left for clips and disks. Anything over `warn_pct` (80%) alerts the sinks once a day.
- **Health**: leaf links, emd agents' camera connections, and when each camera last produced an event.
- **Camera names**: Rename, or **Suggest name**: the camera's latest keyframe goes to the vision model
  (`describe_model`, else the model cvkit-verify uses; needs `OPENROUTER_API_KEY`), which answers with a short
  name ("Car park entrance") and a 1-2 sentence description of the view, never identifying people or plates.
  The description shows under the name on Cameras and Health. **Name unnamed cameras** does every camera with
  no name yet and says the cost first (about $0.0002 a call with a flash model). Stored in KV `cvkit_cameras`
  with `name_source` "user" or "model": a typed name is never replaced except by the owner's apply.
  `auto_describe = true` (default off) names a camera when it first heartbeats, one call every
  `describe_every_s` (20), up to `describe_max_usd_day` ($0.50), and not once cvkit-verify's budget is used.
  API: `POST /api/cameras/{site}/{camera}/describe[?apply=1]`, `POST /api/cameras/describe[?dry=1]` (owner).
- **Investigations**: a case file of events. Adding an event copies its clip (fetched from the edge box), its
  snapshot and its verdict onto the hub, so they outlive the edge box's own clip and the 7-day streams: KV
  `cvkit_investigations` for the investigation and its items, object store `cvkit_investigation_clips` for the
  clips and snapshots, both file storage with no max age and no TTL. If the box no longer has the clip, the event
  and snapshot are kept and the item says so. Owners and reviewers open investigations, add events and notes, and
  close or reopen them; only an owner removes an item or deletes an investigation (with a confirmation). Export
  is a zip of the clips, snapshots, `manifest.json`, `manifest.html` and `SHA256SUMS`. The store sits behind
  `InvestigationStore` (investigations.py), so a cloud (S3) backend can replace NATS later. The space they take
  shows under Storage; `[console] investigation_max_bytes` caps it (a full store refuses new clips, it never drops
  old ones).

Configured by the `[console]` table in the config (edges, disks, threshold). It is reachable only on the
tailnet: the Service is ClusterIP and nas01 proxies it with
`sudo tailscale serve --bg --https=8444 http://<cvkit-console ClusterIP>:80`
(https://nas01.tail7d57a9.ts.net:8444/). Re-run that if the Service is ever recreated (its ClusterIP changes).

### Search

The **Search** tab looks through the whole event history, not just what the console holds in memory: words from
the vision model's description ("ladder", "white ute", "hi-vis"), the camera, the label (the edge's, the model's, or a
family seen elsewhere in the frame), the verdict and a date range. Results are the usual event cards. `GET
/api/search?q=&site=&camera=&label=&state=&from=&to=&page=&sort=` answers in the shape of `/api/events` and keeps to
the same sites the person may see.

Search is a cvkit+ cloud feature; nas01 runs it as a stand-in (`deploy/search.yaml`): a one-node OpenSearch 2.x
(Apache-2.0) and `cvkit-indexer`, which follows DETECT (`events.>`, never the snapshots) and VERIFIED with durable
consumers, plus the review marks in KV. One document per event, updated by its start, end, verdict, alert, clip
and review mark; gate episodes go in their own index. One index per month, 13 months kept. Without
`CVKIT_SEARCH_URL` the route answers 404 and the tab stays hidden. `search.py` keeps the index behind a small `Index`
interface (`MemoryIndex` for tests; a SQLite FTS5 one for the free edition can follow).

### Tags, known subjects and plain-English rules

- **Tags.** Any event can carry free-text tags (event dialog, under Your review): "staff", "delivery", "forest raven".
  Filter on them, or on a recognised name or kind, with the search box on the Events tab.
- **Known subjects** (Admin > Known subjects). In an event, *This is...* names what's in the box (Sam, Bella, the
  red ute). Its crop is kept as a reference picture in KV `cvkit_subjects` (up to 4 per subject). cvkit-verify sends
  a site's pictures for the detected family with each cloud check (`identify = "always"`, the default; `"rules"` only
  when a rule needs it; `"off"`) and the model says which subject, if any, it is: events then show the name. This is
  comparison by the vision model, not face recognition: no templates or embeddings are stored, and it is only as good
  as the model's eye on small fisheye crops. Each picture adds input tokens to the call (2 per subject are sent,
  at most 6 subjects).
- **Don't-alert regulars.** Your own car, a neighbour's car parked there every day, a staff member: in the event,
  *Draw a box on the picture* (drag round them; the server crops the stored snapshot, not the thumbnail), name them,
  tick *Don't alert for this one* and save. Rules then skip that subject unless a rule names it in `subjects`, which
  also silences a parked car the gate keeps firing on. Add more pictures by saving other events under the same name
  (by day and by night, from another camera). The event shows *Matched: Our car, not alerted* (`suppressed` on the
  verified event): "matched" is the vision model's "probably", from your pictures. Don't-alert subjects are always
  among the ones sent with a check. On Hailo-only or unchecked events nothing is recognised, so they alert as before.
- **Watch for what's described.** A rule can add `watch_for`, a short description ("a delivery van, courier, or
  someone dropping off a parcel", "a possum"), `subjects` (only Bella or Max) or `unknown_only` (a stranger, someone
  else's dog). The model answers these in the same call that verifies the detection. The watch phrases of the rules
  that could fire on that camera at that hour go in the prompt as a numbered list, and the model answers with ids
  (`"matches": ["w1"]`). With the 8 Dec model that is about 50 input tokens a phrase plus a few output tokens, about
  $0.00002 a call for two phrases (+10-15%). A `watch_for` rule alerts when the thing *arrives*: not again while
  the same camera keeps matching it (a parked van), only after the camera hasn't matched it for `rearm_s` (default
  1800 s). The alert reads "Delivery: white van with green markings, Parking". Such rules never fire on Hailo-only
  or unchecked events. The edge detector still needs a broad class for the thing (car, truck, person) under Admin >
  Detection labels.
- **Plain-English rules.** The Watch rules tab has a box for describing a rule in your own words; a language model
  (the config's `model`, through OpenRouter: the console needs `OPENROUTER_API_KEY`) turns it into rule edits shown
  unsaved in the editor. The same tools are offered over MCP at `POST /api/mcp` (JSON-RPC: `initialize`,
  `tools/list`, `tools/call` with `list_rules`, `list_cameras`, `list_subjects`, `add_rule`, `update_rule`,
  `remove_rule`), where writes save straight away. Owner only, through the console's normal sign-in.

### A site's own console (reviewer role)

The same console can run at a site, straight against the edge box's NATS, for the people who work there
(`deploy/k8s-site.yaml`, `deploy/deploy-site.sh <site dir>`; the site dir with its config and names is never
committed):

- **No hub, no cvkit-verify needed.** `detect_stream` names the edge's stream (`EDGE_DETECT`). When
  `verified_stream` is empty or names a stream that doesn't exist, events come from the Tier 1 start events
  themselves (state *Detected*), the cloud switch is hidden and rules show as configured. Once cvkit-verify runs
  there (`cvkit-site-verify`, off until the site has its own OpenRouter key) and writes VERIFIED, restart the
  console and it shows verdicts.
- **`role = "reviewer"`**: view every tab and mark events correct / false alarm with a note. Every other write
  (rules, cloud switch, camera names, app devices and test pushes, anything added later) answers 403, and the
  page hides those controls. `role = "owner"` (the default) is everything, as before. With `[auth] mode = "basic"`
  the shared login itself is an owner (the site's admin, Admin tab included) unless `basic_role` says otherwise;
  with `mode = "oidc"` each person's role comes from `[auth.users]`.
- **`sites = ["..."]`**: only those sites' events, cameras, analytics and health; other sites' cameras can't be
  asked for stills, clips or timelines.
- **On the LAN** through the node's Traefik with one shared login (basicAuth; the htpasswd line in Secret
  `cvkit-site-console-auth`, the password itself in `cvkit-site-console-login` for the owner to hand out).
  Plain HTTP on the site LAN: add a TLS certificate before exposing it any wider.
