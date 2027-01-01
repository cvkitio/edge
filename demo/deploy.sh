#!/usr/bin/env bash
# Run the public demo (detector + its own NATS + a read-only console + cvkit-verify replaying recorded verdicts) on a
# single-node k3s, in its own namespace.
#
#   demo/deploy.sh <demo dir>        the build_feeds.py output, after make_configs.py has written
#                                    detect-<i>.toml (one per detector shard) and console.toml into it
#
# Builds cvkit-detect and cvkit-verify from this checkout, imports them into k3s (no registry needed on a
# single node), creates the ConfigMaps from the demo dir and applies demo/k8s.yaml. The stream server
# (demo/compose.yml) runs separately. KUBE_CONTEXT (default nas01), NAMESPACE (default cvkit-demo),
# SKIP_BUILD=1 to reuse the images of this commit, SKIP_TESTS=1 to skip the console tests.
# verify.toml (make_configs.py) runs cvkit-verify in replay mode; <demo dir>/vision-cache.jsonl (demo/record.sh), when
# there, is uploaded to the demo NATS object store it replays from.
set -euo pipefail
DEMO=$(cd "${1:?usage: demo/deploy.sh <demo dir>}" && pwd)
cd "$(dirname "$0")/.."
CTX=${KUBE_CONTEXT:-nas01}
NS=${NAMESPACE:-cvkit-demo}
[ -f "$DEMO/console.toml" ] && [ -f "$DEMO/detect-0.toml" ] ||
  { echo "$DEMO/console.toml or detect-0.toml missing: run demo/make_configs.py first" >&2; exit 1; }
SHARDS=$(ls "$DEMO"/detect-*.toml | wc -l)
TAG=$(git rev-parse --short HEAD)$(git diff --quiet -- components || echo "-dirty")
k() { kubectl --context "$CTX" -n "$NS" "$@"; }

if [ -z "${SKIP_BUILD:-}" ]; then
  if [ -z "${SKIP_TESTS:-}" ]; then
    (cd components/verify && uv run -q --with pytest --with playwright pytest -q tests) ||
      { echo "console tests failed: not deploying" >&2; exit 1; }
  fi
  docker build -q -t "cvkit-detect:demo-$TAG" -f components/detect/docker/Dockerfile components
  docker build -q -t "cvkit-verify:demo-$TAG" components/verify
  for i in "cvkit-detect:demo-$TAG" "cvkit-verify:demo-$TAG"; do
    docker save "$i" | sudo -n k3s ctr -n k8s.io images import - >/dev/null
  done
fi

kubectl --context "$CTX" get ns "$NS" >/dev/null 2>&1 || kubectl --context "$CTX" create ns "$NS"
k create configmap cvkit-demo-detect $(for f in "$DEMO"/detect-*.toml; do printf -- '--from-file=%s ' "$f"; done) \
  --dry-run=client -o yaml | k apply -f -
# Before shards the detector was one Deployment with one volume: replaced by the StatefulSet (its clips go too).
k delete deploy/cvkit-demo-detect pvc/detect-data --ignore-not-found
k create configmap cvkit-demo-console --from-file=config.toml="$DEMO/console.toml" --dry-run=client -o yaml | k apply -f -
[ -f "$DEMO/verify.toml" ] || { echo "$DEMO/verify.toml missing: run demo/make_configs.py" >&2; exit 1; }
k create configmap cvkit-demo-verify --from-file=config.toml="$DEMO/verify.toml" --dry-run=client -o yaml | k apply -f -
sed -e "s|NAMESPACE|$NS|g" -e "s|SHARDS|$SHARDS|g" -e "s|DETECT_IMAGE|docker.io/library/cvkit-detect:demo-$TAG|g" \
    -e "s|VERIFY_IMAGE|docker.io/library/cvkit-verify:demo-$TAG|g" demo/k8s.yaml | k apply -f -
# Public exposure guards (demo/public.yaml): proxy-side method/path filter, limits, headers, NetworkPolicies.
# The detector may reach only the stream server named in its config.
stream=$(grep -o -m1 -E 'rtsp://[^/"]+' "$DEMO/detect-0.toml" | sed -E 's#rtsp://([^@]*@)?##')
STREAM_HOST=${stream%%:*}; STREAM_PORT=${stream##*:}; [ "$STREAM_PORT" != "$stream" ] || STREAM_PORT=554
[[ $STREAM_HOST =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "stream host must be an IPv4 address for the NetworkPolicy: $STREAM_HOST" >&2; exit 1; }
# Docker DNATs the stream server's published port to its container, and the NetworkPolicy sees that address:
# allow the container's network too (STREAM_NAT_CIDR, found from the container publishing the port).
if [ -z "${STREAM_NAT_CIDR:-}" ]; then
  c=$(docker ps --filter "publish=$STREAM_PORT" --format '{{.Names}}' | head -1)
  net=$(docker inspect "$c" -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' 2>/dev/null | awk '{print $1}')
  STREAM_NAT_CIDR=$(docker network inspect "$net" -f '{{range .IPAM.Config}}{{.Subnet}}{{end}}' 2>/dev/null || true)
fi
[[ ${STREAM_NAT_CIDR:-} =~ ^[0-9.]+/[0-9]+$ ]] || { echo "can't find the stream server's Docker network: set STREAM_NAT_CIDR" >&2; exit 1; }
sed -e "s|NAMESPACE|$NS|g" -e "s|STREAM_HOST|$STREAM_HOST|g" -e "s|STREAM_PORT|$STREAM_PORT|g" \
    -e "s|STREAM_NAT_CIDR|$STREAM_NAT_CIDR|g" demo/public.yaml | k apply -f -
k rollout status deploy/nats --timeout=120s
for d in statefulset/cvkit-demo-detect deploy/cvkit-demo-console; do
  k rollout restart "$d" >/dev/null
  k rollout status "$d" --timeout=300s
done
# cvkit-verify replays verdicts recorded by demo/record.sh: upload the recording (it reloads it within 15 s)
k rollout restart deploy/cvkit-demo-verify >/dev/null
k rollout status deploy/cvkit-demo-verify --timeout=180s
if [ -s "$DEMO/vision-cache.jsonl" ]; then
  k exec -i deploy/cvkit-demo-verify -- python -m cvkit_verify.replay put nats://nats:4222 \
    cvkit_vision_cache/cache.jsonl < "$DEMO/vision-cache.jsonl"
else
  echo "no $DEMO/vision-cache.jsonl: events show as unverified until demo/record.sh has run" >&2
fi
ip=$(k get svc cvkit-demo-console -o jsonpath='{.spec.clusterIP}')
echo "console: http://$ip (cluster only), and through traefik at http://<node>/cvkit-demo/ (GET/HEAD only)."
echo "Public: tailscale funnel --bg --set-path /cvkit-demo http://127.0.0.1:80/cvkit-demo  (see demo/README.md)"
