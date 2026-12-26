#!/usr/bin/env bash
# Run the public demo (detector + its own NATS + a read-only console) on a single-node k3s, in its own namespace.
#
#   demo/deploy.sh <demo dir>        the build_feeds.py output, after make_configs.py has written
#                                    detect.k8s.toml and console.toml into it
#
# Builds cvkit-detect and cvkit-verify from this checkout, imports them into k3s (no registry needed on a
# single node), creates the ConfigMaps from the demo dir and applies demo/k8s.yaml. The stream server
# (demo/compose.yml) runs separately. KUBE_CONTEXT (default nas01), NAMESPACE (default cvkit-demo),
# SKIP_BUILD=1 to reuse the images of this commit, SKIP_TESTS=1 to skip the console tests.
set -euo pipefail
DEMO=$(cd "${1:?usage: demo/deploy.sh <demo dir>}" && pwd)
cd "$(dirname "$0")/.."
CTX=${KUBE_CONTEXT:-nas01}
NS=${NAMESPACE:-cvkit-demo}
for f in detect.k8s.toml console.toml; do
  [ -f "$DEMO/$f" ] || { echo "$DEMO/$f missing: run demo/make_configs.py first" >&2; exit 1; }
done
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
k create configmap cvkit-demo-detect --from-file=detect.toml="$DEMO/detect.k8s.toml" --dry-run=client -o yaml | k apply -f -
k create configmap cvkit-demo-console --from-file=config.toml="$DEMO/console.toml" --dry-run=client -o yaml | k apply -f -
sed -e "s|NAMESPACE|$NS|g" -e "s|DETECT_IMAGE|docker.io/library/cvkit-detect:demo-$TAG|g" \
    -e "s|VERIFY_IMAGE|docker.io/library/cvkit-verify:demo-$TAG|g" demo/k8s.yaml | k apply -f -
# Public exposure guards (demo/public.yaml): proxy-side method/path filter, limits, headers, NetworkPolicies.
# The detector may reach only the stream server named in its config.
stream=$(grep -o -m1 -E 'rtsp://[^/"]+' "$DEMO/detect.k8s.toml" | sed -E 's#rtsp://([^@]*@)?##')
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
for d in cvkit-demo-detect cvkit-demo-console; do
  k rollout restart "deploy/$d" >/dev/null
  k rollout status "deploy/$d" --timeout=180s
done
ip=$(k get svc cvkit-demo-console -o jsonpath='{.spec.clusterIP}')
echo "console: http://$ip (cluster only), and through traefik at http://<node>/cvkit-demo/ (GET/HEAD only)."
echo "Public: tailscale funnel --bg --set-path /cvkit-demo http://127.0.0.1:80/cvkit-demo  (see demo/README.md)"
