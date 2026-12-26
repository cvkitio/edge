# cvkit viewer app: spec (v1)

> The app now lives in its own repo, `cvkitio/viewer`, which keeps the maintained copy of this spec.
> This copy records the console-side design and the decisions as of 2026-12-04.

Status: draft, 2026-12-04. No code yet.

A Flutter app that shows what cvkit has seen, lets people review it, edit watch rules, check that the
system is healthy, and receive alerts as push notifications. Targets: web, iOS, Android, macOS, Windows.

It is a client of cvkit-console's JSON API (`components/verify/cvkit_verify/console.py`). It adds no new
data store: everything it shows comes from the console, which reads NATS (hub streams `DETECT` and
`VERIFIED`, KV buckets `cvkit_console` and `cvkit_verify`). The console's own web page (`console.html`,
tabs Events / Watch rules / Storage / Health) keeps working; the app is a second client, not a replacement
until it reaches parity.

## 1. Background

```
camera ─> Tier 0 motion gate (encoded stream, no decode)  ┐ edge box: Raspberry Pi 5 + Hailo-8L
       ─> Tier 1 YOLOv8s on the Hailo, tracker, filter    ┘ (cvkit-detect)
              │ NATS JetStream leaf node (domain per edge) ─> hub on nas01
              ▼
       Tier 2 cloud vision model (cvkit-verify, nas01 k3s)
              ├─> events.verified.<site>.<camera>   every event, with verdict
              └─> alerts.<site>.<camera>            rule matched + push sinks (Telegram, ntfy, webhook)
```

There is also an emd-agent edge (Jetson Nano) that records clips; the console reports its clip storage
and camera connections.

Subjects the app cares about indirectly (via the console): `events.motion.*` (Tier 0), `events.detect.*`
(Tier 1, schema `cvkit.detect.v1`), `snapshots.<site>.<camera>.<event_id>` (JPEG with the box drawn),
`events.verified.*` (`cvkit.verified.v1`), `alerts.*` (`cvkit.alert.v1`), and the edge request subject
`edge.thumb.<site>.<camera>` (latest keyframe JPEG), which backs the live stills.

## 2. Goals and non-goals (v1)

Goals
- Review events quickly on a phone: list, snapshot, verdict, mark correct / false alarm with a note.
- Get alerts as native notifications on every target, with a thumbnail where the device can fetch it, a
  deep link to the event, and review actions on the notification itself.
- See every camera's latest still, and detection counts over time per site and per camera.
- Edit watch rules safely (validation and conflict handling as the console does today).
- See storage and health at a glance.
- Work across several sites, with a site switcher and an "all sites" view.
- One codebase, small dependency set, no generated code required to build.

Non-goals (v1)
- Live video, clip playback, or two-way audio. (Clips from emd-agent may come later.)
- Talking to NATS or edge boxes directly. The app only talks to the console over HTTPS.
- Camera or edge configuration (groups, Tier 0/1 tuning, model choice). Those stay in config/KV.
- User administration UI. Users and roles are managed out of band until M3 says otherwise.
- Full offline editing. Offline is read-only plus a queue of review marks.

## 3. Screens

Every screen respects the current site selection (§9). Times are shown in the site's time zone (today
`/api/facets` returns one `tz`; per-site tz is a server change, §6.3).

### 3.1 Events (list)
- Newest first, infinite scroll. Card: snapshot thumbnail, camera, site chip (in "all sites"), local time,
  label (verdict label, else Tier 1 claim label), state badge (`alert` / `real` / `rejected` /
  `unverified`), review mark if any, and "deduped with <event>" when `dedupe_of` is set.
- Filters (same as the console): camera, label (person, vehicle, bicycle, animal), state, review mark
  (`false_alarm`, `correct`, `none`), day / since-until. Filters live in the route query so a link
  reproduces the view.
- Paging: `GET /api/events?...&limit=50&before=<last event_id>` until `more` is false.
- Dates (built): `date_from` / `date_to` (`YYYY-MM-DD`, both inclusive, either optional) are calendar days in
  the console's time zone (`tz` in `/api/facets`), converted on the server, so the app sends the day and not
  its own midnights. `since` / `until` (ISO timestamps with any offset, or epoch seconds) still work and are
  compared as instants; with both kinds the narrower bound wins. A bad date answers 400. Paging with
  `before` keeps the range. The console offers Today, Yesterday, Last 7 days, Last 30 days and a custom range.
- Removed cameras' events are left out (see §3.3); an owner can add `include_removed=1`.
- Refresh: pull to refresh; in the foreground, poll for newer events every 15 s (§7.3).

### 3.2 Event detail
- Snapshot full width (`/api/snapshot/{eid}`), pinch/scroll zoom (`InteractiveViewer`). The box is
  already drawn on the JPEG by cvkit-detect; `claim.bbox` is normalised `[x0, y0, x1, y1]` (0..1) and is
  used to centre the zoom.
- "Enhance" button: super-resolution crop of the box, `GET /api/snapshot/{eid}/zoom` (built: JPEG with an `X-Zoom-Method` header). Show the
  plain crop scaled up immediately, replace it when the SR image arrives, cache it.
- Verdict: real/rejected, label, people count, confidence, description; model, fallback model if used,
  latency, cost; status `unverified` with its `reason`.
- Tier 1 claim: label, confidence, model.
- Alert, if one was raised: rule name, cameras, sinks it went to.
- Review: buttons "Correct" and "False alarm", optional note (max 500 chars), "Clear".
  `POST /api/events/{eid}/review` with `{mark, note}`; empty mark and note deletes the review.
- "Snapshot no longer kept" placeholder on 404 (DETECT retention has passed).
- Previous/next within the current filter (keyboard arrows on desktop, swipe on phone).

### 3.3 Cameras grid
- Grid of tiles from `GET /api/cameras?site=` (site, edge, camera, `live`, state, fps, gate, gate_duty,
  last_error, `last_event {event_id, ts, state, label}`); still from `GET /api/live/{site}/{camera}?w=640`
  (JPEG, `X-Frame-Ts` header; 503 with a reason when the edge or camera has no picture). Tiles with
  `live: false` (e.g. emd agents) show no still.
- Stills are fetched from the edge on demand over the leaf link, so: refresh visible tiles only, every
  10 s by default (setting), at most 4 requests in flight, pause when the app is backgrounded or the tab
  hidden, show the previous image while the next one loads.
- Tap a tile: larger still with manual refresh, and that camera's recent events.
- Removing a camera (built, owner only; 403 for reviewer and viewer, 404 for a site the person can't see):
  `DELETE /api/cameras/{site}/{camera}` hides it from `/api/cameras`, `/api/facets` and the default
  `/api/events` (KV `cvkit_cameras_removed`, record `{site, camera, by, at}`). Nothing is deleted: events and
  clips age out as usual. The reply adds `still_detected_by` (edges whose heartbeat still lists it) and a
  `warning` to show when that list isn't empty (detection stops only when the camera leaves that edge's
  detect.toml). `GET /api/cameras/removed` lists them (same fields plus `name`);
  `POST /api/cameras/{site}/{camera}/restore` brings one back (404 if it isn't removed). An owner can pass
  `include_removed=1` to `/api/cameras` (removed ones carry `removed: {...}`) and `/api/events`.

### 3.4 Analytics
- Detections over time for the selected site (or all sites), stacked by label, and per camera
  (small multiples or a camera picker). Range presets: 24 h, 7 d, 30 d; bucket follows the range
  (hour / hour / day).
- Funnel for the range: motion openings (Tier 0) -> Tier 1 start events (Hailo) -> Tier 2 kept /
  rejected / unverified -> alerts. Show counts and drop-off percentages.
- Endpoint (built): `GET /api/analytics?site=&camera=&days=1..31&bucket=hour|day` returning
  `{buckets: [epoch s...], total: {motion, hailo, real, rejected, unverified, alerts: [n per bucket]},
  cameras: {cam: {same series}}, funnel: {cam: {motion, hailo, real, rejected, unverified, alerts, correct,
  false_alarm}}, labels: {label: n}, sites: [...], tz}`. Day buckets start at local midnight in `tz`.
  The web console stacks real/rejected/unverified per bucket; per-label series aren't returned yet.
- Charts: `fl_chart` line/bar. Tapping a bar opens Events filtered to that bucket.

### 3.5 Watch rules
- List of rules with enabled toggle; edit form per rule: name (unique, max 80), labels (subset of person,
  vehicle, bicycle, animal), cameras (names or fnmatch patterns, default `*`), hours (`HH:MM-HH:MM`, may
  wrap midnight, optional), min confidence 0..1, cooldown seconds, "also alert when unverified".
- Client-side validation mirrors `Rule.from_dict` so errors show before save; the server is still the
  authority (400 text shown verbatim).
- Save the whole list: `PUT /api/rules {rules, revision}`. On 409, show "rules changed since you loaded
  them", offer reload, and keep the user's edits visible for re-applying.
- When `GET /api/rules` returns `source: "config"` (KV not seeded), show a note that the first save
  seeds KV.
- Multi-site: rules today have no site field (`cameras` patterns only). Until a `sites` field exists
  (§6.3), the editor shows rules as global.
- Hidden for users without the editor role (M3).

### 3.6 Storage
- Table/cards from `GET /api/storage`: where, name, kind (stream / clips / disk), used, limit, %,
  growth per day, steady-state size (streams with max age) or days left (clips, disks), errors per item.
- Highlight items over `warn_pct`. "Check now" calls `?refresh=1`. Show `checked` time.

### 3.7 Health
- From `GET /api/health`: leaf links (name, RTT, messages in), emd agents (cameras connected / total),
  cameras (site, camera, events, last event age; stale ones flagged).
- Do not show leaf `ip` fields in the UI (they are private addresses); keep them out of logs too.

### 3.8 Settings
- Servers: one or more console base URLs (profiles), e.g. tailnet and, later, a public endpoint. Shows
  reachability and which one is active.
- Account (M3): sign in/out, current user and roles.
- Notifications: enable/disable on this device, per-site and per-camera subscriptions, per-rule
  subscriptions, labels, include unverified alerts, include system alerts (storage, benchmark), quiet
  hours with "let these rules through" exceptions, test notification button.
- Display: theme (system/light/dark), time format, camera grid refresh interval.
- About: app version, server version (`/api/health` or a new `/api/version`), licences.

## 4. Navigation and responsive layout

Routes (`go_router`), also used as deep links:

```
/events                    ?site=&camera=&label=&status=&review=&since=&until=
/events/:eid
/cameras                   ?site=
/cameras/:site/:camera
/analytics                 ?site=&camera=&range=
/rules
/storage
/health
/settings, /settings/notifications, /settings/servers
```

Layout by width:
- Phone (< 600 dp): bottom `NavigationBar` with Events, Cameras, Analytics, Rules, More (Storage,
  Health, Settings). Event detail is a pushed page.
- Tablet / small window (600-1024): `NavigationRail`; Events is still list then detail.
- Desktop / wide web (> 1024): extended rail, Events is a list-detail split view (selected event on the
  right, keyboard j/k or arrows to move, c / f to mark correct / false alarm).
- Site switcher in the app bar on every screen: "All sites" plus each site; the choice is remembered
  per device and carried in the route (`site=`).

Material 3 with system light/dark. No custom design system in v1.

## 5. State management and packages

Keep the dependency list short; every package below has a clear job and supports all five targets unless
noted.

| Package | Why |
|---|---|
| `flutter_riverpod` | Async state with caching, refresh and cancellation (providers per query), easy to override in tests. Used without code generation. |
| `go_router` | Declarative routes, URL sync on web, deep links from notifications. |
| `http` | The API surface is small JSON over HTTPS; `dio` adds little. One client wrapper handles base URL, auth header, timeouts, errors. |
| `fl_chart` | Analytics charts; pure Dart, all platforms. |
| `firebase_core`, `firebase_messaging` | Push on iOS, Android, web, macOS (§8). Not Windows. |
| `flutter_local_notifications` | Android action buttons, foreground display, Windows toasts, notification categories on iOS/macOS. |
| `shared_preferences` | Small settings (site, theme, filters). |
| `flutter_secure_storage` | Tokens (M3), device id, action secret. Keychain / Keystore / DPAPI; web falls back to session storage. |
| `path_provider` + `flutter_cache_manager` | On-disk JSON and image cache with size cap (§7). |
| `intl` | Dates in the site time zone, number formatting. |
| `flutter_appauth` (M3) | OIDC auth code + PKCE on mobile/desktop; web uses a redirect flow. |

Not used, on purpose: `freezed` / `json_serializable` (about ten small models; hand-written
`fromJson` with tests against real payloads is less build machinery), `bloc` (more ceremony than this app
needs), a local database (the cache is a few JSON pages and images).

Code layout:

```
lib/
  api/        client.dart (http wrapper), endpoints, errors
  models/     event.dart, verdict.dart, alert.dart, review.dart, rule.dart, storage.dart, health.dart,
              facets.dart, analytics.dart, device.dart
  state/      providers per feature (events query, event, rules, storage, health, sites, settings)
  features/   events/, cameras/, analytics/, rules/, storage/, health/, settings/
  push/       registration, handlers, actions, deep links
  ui/         shell (nav, site switcher), shared widgets
```

## 6. API client and models

### 6.1 Client
- Base URL from the active server profile. All requests carry `Accept: application/json`, a 10 s timeout
  (30 s for SR zoom and live stills), and, from M3, `Authorization: Bearer <token>`.
- Errors: map 400 (show server text), 404 (gone / unknown), 409 (rules conflict), 401/403 (sign in /
  no access, M3), network failure (offline banner, §7).
- Images (snapshot, zoom, live) go through the same client so auth headers apply; the web build is
  served same-origin by the console (§11) so there is no CORS to configure in the tailnet phase.

### 6.2 Models (from the current payloads)

`Event` = one row of `GET /api/events` (a `cvkit.verified.v1` document plus console fields):

```
event_id, site, camera, edge, ts (UTC ISO 8601 with ms, "+00:00"), verified_at
claim      {label, confidence, bbox [x0,y0,x1,y1] normalised, model}
status     "verified" | "unverified";  reason (why unverified)
real       true | false | null
verdict    {real, label, people, confidence, description} | null
model, fallback_from, cost, latency_s, group, dedupe_of, snapshot {subject, bytes}
state      "alert" | "real" | "rejected" | "unverified"        (added by the console)
alert      cvkit.alert.v1 {rule, site, cameras, label, status, text, event_id, ts, sinks, verdict} | null
review     {mark: "false_alarm" | "correct" | "", note, at} | null
```

Response wrapper: `{events: [...], more: bool, total: int}`. `limit` is capped at 500 server-side.
`since` / `until` are compared as strings against `ts`, so the app sends UTC in the same format.

Others: `Facets {cameras, tz}`; `Rule` (fields in §3.5) and `{rules, revision, source?}`;
`StorageItem {where, kind, name, bytes, limit, pct, messages, per_day, steady, days_left, max_age_days,
cameras, error}` with `{items, checked, warn_pct}`; `Health {leafs, agents, cameras}`.

Parsing is tolerant: unknown fields ignored, missing optional fields null, unknown enum values shown as
text. Fixtures for tests are captured from the live console and scrubbed (§12).

### 6.3 Server changes the app needs

Existing endpoints are enough for M0 except multi-site. Needed in the console (small, additive):

| Change | Why | Milestone |
|---|---|---|
| ~~`site=` filter on `/api/events`~~ (built) | Site switcher; camera ids are only unique within a site. | M0 |
| `/api/facets` returns `sites: [{id, name, tz, cameras: [...]}]` (keep `cameras`, `tz`) | Site list, per-site time zone. | M0 |
| `/api/version` (or version in `/api/health`) | Client/server compatibility check. | M0 |
| `GET /api/events/{eid}` | Open an event from a notification without paging. | M1 |
| `?w=` thumbnail size on `/api/snapshot/{eid}` | Smaller list and notification images. | M1 |
| `sites` field on rules | Per-site rules. | M2 |
| `GET /api/stream` (SSE of new events/alerts) | Live list without polling; Windows notifications while running. Optional. | M2 |
| Device registration and push endpoints (§8.3) | Notifications. | M2 |
| Auth, roles, `reviewed_by` on reviews (§10) | Multi-user. | M3 |

Built alongside this spec: `GET /api/cameras`, `GET /api/live/{site}/{camera}?w=`, `GET /api/analytics`,
`GET /api/snapshot/{eid}/zoom`, `site=` on `/api/events`, and `sites` / `site_cameras` in `/api/facets`
(plain names for now, not the `{id, name, tz}` objects proposed above).

## 7. Offline and caching

- Events: the first page of each recently used filter (last 5) is cached as JSON on disk with its fetch
  time. On launch show the cache, then refresh. When the server is unreachable, show a banner "Offline,
  last updated hh:mm" and keep the cached data browsable.
- Images: snapshots and SR crops in `flutter_cache_manager` with a 200 MB cap and 7-day expiry (the
  console already sends `Cache-Control: private, max-age=86400` for snapshots). Live stills are never
  cached beyond the current view.
- Review marks made offline go into an outbox (secure storage, ordered) and are sent when the server is
  reachable; the card shows "pending". Reviews have no revision on the server, so the last write wins;
  that is acceptable for one-mark-per-event data.
- Rules, storage and health are not editable / refreshable offline; show the last fetched copy read-only.
- Web: rely on the browser HTTP cache only; no service-worker data cache in v1 (the service worker is
  only for push).

### 7.3 Freshness
- Foreground: poll `/api/events` (current filter, newest page) every 15 s; with `/api/stream` (if built)
  switch to SSE and stop polling. Storage and health refresh on open and on pull.
- Background: nothing polls. Notifications are the background channel.

## 8. Notifications

### 8.1 What exists today
`Alerter.push` (alerts.py) sends every alert to env-configured sinks: Telegram (photo + caption), ntfy
(photo + title), webhook (JSON). It is called by cvkit-verify for rule matches and by cvkit-console for
storage warnings. Every alert is also published on `alerts.<site>.<camera>` (`cvkit.alert.v1`). There
is one audience: whoever is on the Telegram chat / ntfy topic.

### 8.2 Platform transports

| Target | Transport | Notes |
|---|---|---|
| Android | FCM | Data messages, displayed by `flutter_local_notifications` so action buttons work. |
| iOS | APNs, via FCM | APNs auth key (.p8) uploaded to the Firebase project. Category with actions; Notification Service Extension to attach the thumbnail. |
| macOS | APNs, via FCM | `firebase_messaging` supports macOS; same APNs key. Needs a signed build with the push entitlement. |
| Web | Web Push (VAPID), via FCM | FCM web needs a VAPID key pair (generated in Firebase) and a service worker. Safari supports Web Push for sites added to the Home Screen on iOS; action buttons are not supported on Safari. |
| Windows | none in v1 via FCM | Options below. |

Windows options:
1. In-app only (recommended for v1): while the app is running (it can minimise to the tray), it follows
   `/api/stream` (or polls every 15 s) and shows Windows toasts via `flutter_local_notifications`.
   Nothing arrives when the app is closed.
2. WNS: true push when closed. Needs an MSIX-packaged app, a Partner Center / Entra app registration and
   a server-side WNS client. Defer until a Windows user needs it.
3. ntfy desktop or Telegram desktop as the closed-app fallback, using the existing sinks.

### 8.3 Recommended approach

Use FCM HTTP v1 as the single server-side API for Android, iOS, macOS and web (`firebase_messaging` in
the app), and the in-app approach for Windows.

Trade-offs:
- For: one server code path and one credential (a Google service account) instead of three (APNs .p8 +
  FCM + VAPID/pywebpush); FlutterFire handles token refresh and platform setup; FCM is free.
- Against: depends on Google (and Apple) for delivery, and the payload passes through both. Mitigation:
  payloads carry no image bytes and no secrets, only ids, short text and a URL (§8.5). A Firebase project
  is needed for a non-Firebase backend.
- Alternative (direct): APNs HTTP/2 with a .p8 key for iOS/macOS, FCM for Android only, `pywebpush` with
  our own VAPID keys for web. Removes Google from the Apple and web paths; triples the server code and
  key handling. Worth it only if Google dependency is a hard no.

Secrets (all in 1Password, Automation vault; injected into the `cvkit-verify` k8s Secret by
`deploy.sh` with `op read`, one field at a time, as today; never in the repo or the app):
- `FCM_SERVICE_ACCOUNT_JSON` (Google service account with the Firebase Cloud Messaging API role).
- `PUSH_ACTION_KEY` (HMAC key for notification action tokens and signed thumbnail URLs, §8.6).
- The APNs .p8 key is uploaded to Firebase once; keep the original in 1Password too.
- Firebase client config (`google-services.json`, `GoogleService-Info.plist`, web config) contains
  public identifiers, not secrets, but keep it out of a public repo anyway and inject it in CI.

### 8.4 Server side

1. Device registry. New KV bucket `cvkit_push` (history 1), key = device id (random UUID made by the app
   on first run). Value:
   ```
   {device_id, user (tailnet login or OIDC subject), platform: ios|android|macos|web|windows,
    token (FCM token; none for windows), app_version, name, created, last_seen,
    subs: {sites: ["*"] | [...], cameras: ["site/cam", "site/*"], rules: ["*"] | [...],
           labels: [...], unverified: true, system: false},
    quiet: {tz, from: "22:00", to: "06:30", allow_rules: [...]} | null,
    enabled: true}
   ```
2. Console endpoints:
   - `POST /api/devices` register or refresh `{device_id, platform, token, app_version, name}`; called on
     launch and on token refresh.
   - `GET /api/devices` (own devices), `DELETE /api/devices/{id}`.
   - `GET/PUT /api/devices/{id}/subscriptions` `{subs, quiet}`.
   - `POST /api/devices/{id}/test` sends a test notification.
   - `POST /api/push/action` for notification actions (§8.6).
3. Push sink. A `push` sink in alerts.py next to Telegram/ntfy/webhook, enabled by
   `FCM_SERVICE_ACCOUNT_JSON`. In `Alerter.push(title, text, jpeg, doc)` it loads the registry (cached,
   refreshed every 60 s like the rules), selects devices whose `subs` match the alert's site, cameras,
   rule, label and status (system messages like storage warnings only to `system: true` devices), drops
   devices in quiet hours unless the rule is in `allow_rules`, and sends one FCM v1 request per device.
   It returns `push` in the sink list when at least one send worked. Devices answered with
   `UNREGISTERED` / `INVALID_ARGUMENT` are disabled in KV.
   - cvkit-verify needs read access to `cvkit_push` (same NATS account, no change) and the new secret.
   - Alternative worth considering: a separate small subscriber on `alerts.>` that does the per-device
     fan-out, so cvkit-verify's alert path never waits on FCM. alerts.py already runs sinks in a thread;
     start with the sink, split later if needed.
4. Collapse bursts: per device and camera group, use the same collapse key (`apns-collapse-id`, Android
   `tag`, web `tag`) so a burst replaces one notification rather than stacking. Rule cooldowns already
   limit the rate.

### 8.5 Payload

```
notification/display:
  title   "person on cam-3"  (+ " (unverified)")     site shown as subtitle in "all sites" users
  body    alert text, e.g. "21:14:05 one person walking along the fence"
data:
  type      "alert" | "system" | "test"
  eid       event id
  site, cameras (comma list), label, rule, status, ts
  thumb     "/api/snapshot/<eid>?w=320"   (relative; resolved against the device's server profile)
  thumb_sig signed public thumbnail URL, only when a public endpoint exists (§8.6)
  link      "/events/<eid>"               (go_router route; also cvkit://events/<eid>)
  action_token  short-lived token for the review actions (§8.6)
```

Under 4 KB (FCM limit); no image bytes. iOS `category = CVKIT_ALERT`, `mutable-content = 1` so the
service extension can fetch the thumbnail; Android channel `alerts` (high importance) and `system`
(default).

### 8.6 Actions and reachability

- Actions: "Correct" and "False alarm" on alert notifications (iOS/macOS categories, Android action
  buttons, web `actions` where supported). Tapping the body opens `/events/<eid>`.
- An action calls `POST /api/push/action {eid, mark, action_token}` in the background without opening
  the app. The token is an HMAC (`PUSH_ACTION_KEY`) over `eid`, device id and expiry (48 h); it only
  allows setting a review mark on that one event, so actions work without a full session in M3. The
  review records `by: <device's user>`.
- If the server is not reachable (phone not on the tailnet), the action is queued in the outbox and sent
  on next launch; the notification is updated to "Will be saved when connected" where the platform
  allows.
- Reachability: delivery is outbound (cluster -> FCM/APNs -> device) and works while the console is
  tailnet-only. Fetching the thumbnail, opening the event and the actions need the device to reach the
  console: Tailscale connected on the device today, or a public authenticated endpoint later. Without
  reachability the notification still shows title and text; the iOS service extension fails quietly
  after a 5 s timeout and leaves the text-only notification.
- With a public endpoint (M3), add `GET /p/thumb/<eid>?exp=&sig=` serving only that snapshot at small
  size, valid 24 h, signed with `PUSH_ACTION_KEY`; put it in `thumb_sig`. This makes thumbnails work
  without Tailscale while exposing nothing else.

## 9. Multi-site

- Every event already carries `site`; snapshot and live-still subjects include it; Health already lists
  `site` per camera. Camera ids are unique only within a site, so the app always keys cameras as
  `site/camera`.
- Site switcher (app bar): "All sites" or one site. It filters Events, Cameras, Analytics and Health,
  and is part of the URL. "All sites" shows a site chip on cards and groups the camera grid by site.
- Per-site time zone from facets (§6.3); "all sites" shows each event in its own site's time with the
  zone abbreviation when sites differ.
- Notification subscriptions are per site and per camera (§8.4).
- Access per site (M3): a user sees only the sites their roles grant; the server filters, the app just
  shows what it gets.

## 10. Access and auth

### 10.1 Today: tailnet only
The console is a ClusterIP Service on nas01's k3s, exposed with `tailscale serve` on
`https://nas01.<tailnet>.ts.net:8444/`. No app-level auth.

- Phones and desktops reach it with the Tailscale app installed and connected (iOS, Android, macOS,
  Windows all have one). The web build is served by the console itself on the same URL.
- `tailscale serve` adds `Tailscale-User-Login` / `Tailscale-User-Name` headers for requests from tailnet
  users. The console can use them now, before real auth, to attribute reviews (`by`) and to own device
  registrations. They are trustworthy only because the pod is reachable solely through serve; this must
  be dropped the moment any other ingress is added.
- Coarse access control is the tailnet ACL (who can reach nas01:8444).

Limits: every user must be on the tailnet (fine for staff, not for customers); there are no roles; a
phone off Tailscale gets notifications but cannot open them.

### 10.2 Future: authenticated public endpoint
Options:
1. OIDC in the console (recommended). The console validates JWT bearer tokens from an identity
   provider; the app signs in with auth code + PKCE (`flutter_appauth`; web redirect). Roles per site
   kept in KV `cvkit_users`: `viewer` (events, cameras, analytics), `reviewer` (+ review marks),
   `admin` (+ rules, storage, health, system alerts). Public ingress through a reverse proxy/tunnel to
   the ClusterIP (Cloudflare Tunnel, or a small cloud proxy). Tailscale access continues for staff.
2. Tailscale Funnel + app auth. Same app-level auth requirement, simpler ingress, but Funnel is meant
   for light traffic and ties the public endpoint to nas01.
3. An access proxy in front (e.g. Cloudflare Access) with no console auth. Works for browsers; awkward
   for native apps and push actions (service tokens), and gives no per-site roles inside the console.

Recommendation: stay tailnet-only through M2 and use the Tailscale identity headers for attribution and
device ownership. In M3, add OIDC with per-site roles to the console and then a public endpoint via a
tunnel; never expose the console publicly before auth is enforced on every route (including snapshots
and live stills). Identity provider choice is an open decision (§14).

## 11. Build and release

- Flutter 3.41.6 (matches the Mac mini build host). `flutter analyze` and `flutter test` in CI on every
  push.
- Web: `flutter build web` in CI; the console image copies the build into the package and serves it at
  `/app/` (same origin, same tailnet URL). No separate hosting.
- iOS and macOS: unsigned check builds can run on the Mac mini with `mac build`, which builds a clean
  checkout of a pushed ref, but today it accepts only a fixed list of apps; the viewer has to be added to
  that tool first. Signed builds go through CI (GitHub Actions macOS runner) with signing material from
  1Password; distribution through TestFlight (iOS and macOS). Push entitlement and the Notification
  Service Extension target are part of the Xcode project.
- Android: no Android SDK on the Mac mini, so APK/AAB builds run in CI on Linux (or nas01 if the SDK is
  added through nas01-tools). Upload key in 1Password; distribution via Play internal testing, then
  closed testing.
- Windows: CI on a Windows runner, packaged as MSIX (`msix` package). Code-signing certificate needed for
  installs without warnings (open decision); sideload first, Store later.
- Versioning: `x.y.z+build` from git tags; CHANGELOG entry per release. The app checks `/api/version`
  and shows a notice when the server is older than it expects.
- Bundle ids: one id for all platforms, e.g. `net.cvkit.viewer`.
- Repo: new public repo gets the MIT licence (`LICENSE` "Copyright (c) 2026 Andrew Sinclair", licence
  field in `pubspec.yaml` metadata/README). No secrets, Firebase config or signing material committed.

## 12. Testing

App
- Model tests: parse real `/api/events`, `/api/rules`, `/api/storage`, `/api/health` responses captured
  from the console and scrubbed (site and camera names replaced, IPs removed).
- API client tests against a fake HTTP server: paging with `before`, 404 snapshot, 409 rules, offline.
- Rule form validation tests mirroring `Rule.from_dict` (same cases as the Python tests).
- Widget tests at 390 dp, 800 dp and 1280 dp widths for the shell, Events list/detail and Rules.
- `integration_test` smoke run on Android emulator and web (Chrome) in CI against a fake console.
- Push handling: unit tests for payload parsing, deep-link routing, outbox replay.
- Manual matrix per release: notification arrives (app foreground, background, killed), thumbnail with
  and without Tailscale, actions, deep link, quiet hours, on each of iOS, Android, macOS, web (Chrome,
  Safari), Windows (in-app).

Server (pytest, next to the existing console/verify tests)
- Device registry CRUD and validation; subscription matching (site, camera patterns, rule, label,
  unverified, system); quiet hours incl. midnight wrap and allow list; FCM client with a mocked
  endpoint, including token invalidation; action token sign/verify/expiry; `site=` filter.

## 13. Milestones

M0: read-only viewer (tailnet)
- App shell, nav, responsive layout, server profiles, site switcher.
- Events list + detail (no review yet), Storage, Health.
- Server: `site=` filter, sites in facets, `/api/version`.
- Web build served by the console at `/app/`; Android debug APK from CI.
- Done when Andrew can browse events on a phone over Tailscale and in a browser.

M1: parity with console.html, plus cameras
- Review buttons and notes, offline outbox, Watch rules editor with 409 handling.
- Cameras grid (live stills), SR zoom, event-by-id endpoint, thumbnail sizes.
- Image and JSON cache, offline banner.
- iOS and macOS builds (TestFlight internal), Android internal testing, Windows MSIX sideload.

M2: notifications and analytics
- Firebase project, FCM in the app (iOS, Android, macOS, web), Windows in-app toasts.
- Console device endpoints, KV `cvkit_push`, push sink in alerts.py, subscriptions UI, quiet hours,
  test notification, actions with action tokens, collapse keys.
- Analytics screen (funnel and time series), per-site rules.
- Tailscale identity headers for review attribution and device ownership.
- Done when an alert reaches each platform with a working deep link and review action.

M3: multi-user and public access
- OIDC sign-in, per-site roles, reviews record the user, role-based UI.
- Public endpoint behind auth via a tunnel; signed thumbnail URLs.
- Store releases (App Store, Play), Windows signing; WNS if needed.

## 14. Decisions

Decided 2026-12-04:

1. Repo: a new repo, `cvkitio/viewer` (MIT licence). Created private; Firebase config and server URLs
   are injected at build time, so it can be made public later without changes.
2. Push: Firebase Cloud Messaging for Android, iOS, macOS and web (§8.3), and for anything else FCM covers.
   Windows stays on in-app toasts for v1, because FCM has no Windows transport.
3. Identity provider: Google sign-in to start (Firebase Authentication, which also gives the app a
   Google ID token the console can verify). Other providers can be added in Firebase later.
4. Public address: a subdomain of cvkit.net (e.g. `app.cvkit.net` for the web app and API) in M3, only
   after auth is enforced on every route.
5. Accounts: a new Google Cloud organisation, under the project owner's Google account, owns the Firebase project
   (FCM, Auth) and the Play Console account. The Apple developer account is still to be confirmed.

Still open:

1. Push sink placement: inside alerts.py in cvkit-verify (as specified) vs a separate `alerts.>`
   subscriber that does the per-device fan-out.
2. Public ingress for M3: Cloudflare Tunnel, a small cloud proxy, or Tailscale Funnel.
3. Who gets access beyond staff (customers per site?), which decides how soon M3 is needed.
4. Should Telegram/ntfy stay as the admin channel once push works, or be retired?
5. Which Apple developer account (personal or a new organisation account) signs the iOS and macOS builds.
