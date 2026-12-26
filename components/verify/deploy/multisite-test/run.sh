#!/usr/bin/env bash
# Test docs/deployment/adding-a-site.md on one machine, with no real cameras and nothing on any cluster.
#
#   DETECT_IMAGE=cvkit-detect:<tag> [VERIFY_IMAGE=cvkit-verify:<tag>] ./run.sh up     start, add site-b, check
#   DETECT_IMAGE=... ./run.sh hub        only the hub side (streams, hub, console, DETECT): add sites yourself,
#                                        by hand (adding-a-site.md 6) or from the Admin tab
#   ./run.sh check                                                                  run the checks again
#   ./run.sh down                                                                   stop and delete everything
#
# DETECT_IMAGE: build it with  docker build -f detect/docker/Dockerfile -t cvkit-detect components/
# VERIFY_IMAGE: any cvkit-verify image (the console's code comes from this checkout); without one, compose
#               builds components/verify.
#
# What `up` does, in the runbook's order:
#   1. secrets: a throwaway leaf password in two mode-600 env files (.work/hub.env, .work/site-b/leaf.env)
#   2. a test camera: the detect image's sample clip, re-encoded as a 640x360 10 fps sub-stream, looped by mediamtx
#   3. the hub: its cvkit-detect (site-a) with the leaf listener, the console, and DETECT sourcing the hub's own
#      EDGE_DETECT (components/detect/deploy/hub-streams.sh --local)
#   4. site-b from the Admin API: preview (the generated detect.toml and nats.conf go into .work/site-b), then
#      Add to the hub (DETECT sources $JS.site-b.API, KV cvkit_sites gets site-b)
#   5. the edge box: site-b's cvkit-detect with that config, a leaf node of the hub
#   6. the checks from the runbook's "Check" steps
set -euo pipefail
cd "$(dirname "$0")"
export DETECT_IMAGE=${DETECT_IMAGE:-cvkit-detect:latest} VERIFY_IMAGE=${VERIFY_IMAGE:-cvkit-verify:multisite-test}
WORK=.work
export CONSOLE_PORT=${CONSOLE_PORT:-28480} MONITOR_PORT=${MONITOR_PORT:-28422}
CONSOLE=http://127.0.0.1:$CONSOLE_PORT
dc() { docker compose "$@"; }
nats_cli() { dc run --rm -T nats "$@"; }
say() { printf '\n== %s\n' "$*"; }

export -f dc nats_cli
wait_for() {   # wait_for <seconds> <description> <command...>
  local t=$1 what=$2 end=$((SECONDS + $1)); shift 2
  while [ $SECONDS -lt $end ]; do
    if "$@" >/dev/null 2>&1; then printf 'PASS  %s\n' "$what"; return 0; fi
    sleep 2
  done
  printf 'FAIL  %s (waited %s s)\n' "$what" "$t"; return 1
}

json() { python3 -c "import json,sys; d=json.load(sys.stdin); $1"; }

check() {
  local ok=0
  say "checks"
  wait_for 60 "hub NATS monitor lists the leaf cvkit-site-b" \
    bash -c "curl -fsS 127.0.0.1:$MONITOR_PORT/leafz | grep -q '\"name\": *\"cvkit-site-b\"'" || ok=1
  wait_for 60 "site-b heartbeat (edge.status.site-b.site-b-edge) reaches the hub" \
    nats_cli nats sub 'edge.status.site-b.>' --count 1 --timeout 45s || ok=1
  wait_for 30 "site-b's own stream answers over the link (--js-domain site-b)" \
    nats_cli nats --js-domain site-b stream info EDGE_DETECT || ok=1
  wait_for 30 "DETECT sources the hub's EDGE_DETECT and \$JS.site-b.API" bash -c \
    "nats_cli nats --js-domain hub stream info DETECT -j | grep -q '\\\$JS.site-b.API'" || ok=1
  wait_for 10 "the site picker lists site-a and site-b" bash -c \
    "curl -fsS $CONSOLE/api/facets | python3 -c \"import json,sys; s=json.load(sys.stdin)['sites']; sys.exit(0 if {'site-a','site-b'} <= set(s) else 1)\"" || ok=1
  wait_for 90 "Admin: site-b leaf up and its camera playing" bash -c \
    "curl -fsS $CONSOLE/api/admin/sites | python3 -c \"import json,sys; r={s['name']: s for s in json.load(sys.stdin)['sites']}['site-b']; sys.exit(0 if r['leaf']=='up' and any(c['state']=='playing' for c in r['cameras']) else 1)\"" || ok=1
  wait_for 240 "a site-b detection is stored in the hub's DETECT" bash -c \
    "nats_cli nats --js-domain hub stream subjects DETECT 'events.detect.site-b.>' | grep -q site-b" || ok=1
  say "Admin sites table"
  curl -fsS $CONSOLE/api/admin/sites | json "
for s in d['sites']:
    print(f\"{s['name']:8} from={s['from']:7} leaf={s['leaf']:8} edges={','.join(s['edges']) or '-':14} cameras={[c['camera']+':'+str(c['state']) for c in s['cameras']]} last_event={s['last_event']}\")"
  [ $ok = 0 ] && say "all checks passed; console: $CONSOLE/#admin" || { say "some checks failed"; return 1; }
}

hub() {
  docker image inspect "$DETECT_IMAGE" >/dev/null || { echo "no image $DETECT_IMAGE: build it or set DETECT_IMAGE" >&2; exit 2; }
  mkdir -p $WORK/media $WORK/site-b
  say "1. secrets (throwaway leaf password, mode-600 files; never printed)"
  if [ ! -f $WORK/hub.env ]; then
    ( umask 077
      pw=$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9')
      printf 'NATS_LEAF_PASSWORD=%s\n' "$pw" > $WORK/hub.env
      printf 'LEAF_URL=nats-leaf://leaf:%s@hub:7422\n' "$pw" > $WORK/site-b/leaf.env )
  fi
  ls -l $WORK/hub.env $WORK/site-b/leaf.env

  say "2. test camera"
  if [ ! -f $WORK/media/loop.mp4 ]; then
    id=$(docker create "$DETECT_IMAGE")
    docker cp "$id:/opt/cvkit/samples/person-bicycle-car-detection.mp4" $WORK/media/sample.mp4 >/dev/null
    docker rm "$id" >/dev/null
    docker run --rm --entrypoint ffmpeg -v "$PWD/$WORK/media:/m" bluenviron/mediamtx:1.9.3-ffmpeg -loglevel error -y \
      -i /m/sample.mp4 -vf scale=640:360,fps=10 -c:v libx264 -preset veryfast -g 10 -bf 0 -an /m/loop.mp4
  fi
  ls -l $WORK/media/loop.mp4

  say "3. hub: detector (site-a) + NATS with leaf listener, console, DETECT"
  dc up -d streams hub console
  wait_for 90 "console answers" curl -fsS $CONSOLE/healthz
  wait_for 60 "hub's EDGE_DETECT exists (its detector has started)" nats_cli nats stream info EDGE_DETECT
  nats_cli sh /deploy/hub-streams.sh --local
  say "hub ready: console $CONSOLE/#admin, leaf listener 127.0.0.1:${LEAF_PORT:-7422}, camera rtsp://streams:8554/loop"
}

up() {
  hub

  say "4. site-b from the Admin API (what the Add site form sends)"
  body='{"name":"site-b","mode":"leaf","hub":"hub:7422","backend":"onnx","labels":["person","car","truck","bicycle"],
         "cameras":"loop-b rtsp://streams:8554/loop","image":"'"$DETECT_IMAGE"'"}'
  curl -fsS -H 'Content-Type: application/json' -d "$body" $CONSOLE/api/admin/sites/preview | json "
for f in d['files']:
    open('$WORK/site-b/' + f['name'], 'w').write(f['text'])
print('wrote', ', '.join(f['name'] for f in d['files']))
print(d['run'])"
  if curl -fsS $CONSOLE/api/admin/sites | json "sys.exit(0 if any(s['name'] == 'site-b' and s['from'] == 'admin' for s in d['sites']) else 1)"; then
    echo "site-b is already on the list"
  else
    curl -fsS -H 'Content-Type: application/json' -d "$body" $CONSOLE/api/admin/sites | json "print('hub side:', d['stream'])"
  fi

  say "5. site-b's edge box (its own NATS, domain site-b, leaf of the hub)"
  dc --profile site-b up -d site-b
  check
}

case "${1:-up}" in
  up) up ;;
  hub) hub ;;
  check) check ;;
  down) dc --profile site-b --profile tools down -v --remove-orphans; rm -rf $WORK ;;
  *) echo "usage: $0 up|hub|check|down" >&2; exit 2 ;;
esac
