#!/usr/bin/env bash
# Build cvkit-verify, push it to a site cluster's registry, and run cvkit-console there for the site's staff.
#
#   components/verify/deploy/deploy-site.sh components/verify/deploy/sites/<name>
#
# See deploy/k8s-site.yaml for what the site dir holds (console.toml, site.env; never committed). The registry
# must be reachable at REGISTRY_PUSH from here, e.g. a port-forward of the cluster's in-cluster registry:
#   kubectl --context <ctx> -n default port-forward svc/registry 32000:5000
# The login is generated on the first deploy and kept after that; the password never leaves the cluster.
set -euo pipefail
SITE_DIR=$(cd "${1:?usage: deploy-site.sh <site dir>}" && pwd)
cd "$(dirname "$0")/.."
# shellcheck disable=SC1091
source "$SITE_DIR/site.env"
: "${KUBE_CONTEXT:?site.env: KUBE_CONTEXT}" "${NAMESPACE:?site.env: NAMESPACE}" "${LOGIN_USER:?site.env: LOGIN_USER}"
REGISTRY=${REGISTRY:-localhost:32000}
REGISTRY_PUSH=${REGISTRY_PUSH:-$REGISTRY}
MATCH=${MATCH:-'PathPrefix(`/`)'}
[ -f "$SITE_DIR/console.toml" ] || { echo "$SITE_DIR/console.toml missing" >&2; exit 1; }
k() { kubectl --context "$KUBE_CONTEXT" -n "$NAMESPACE" "$@"; }

TAG=$(git rev-parse --short HEAD)$(git diff --quiet -- . || echo "-dirty")
if [ -z "${SKIP_TESTS:-}" ]; then
  uv run -q --with pytest --with playwright pytest -q tests || { echo "tests failed: not deploying" >&2; exit 1; }
fi
docker build -q -t "cvkit-verify:$TAG" .
docker tag "cvkit-verify:$TAG" "$REGISTRY_PUSH/cvkit-verify:$TAG"
docker push -q "$REGISTRY_PUSH/cvkit-verify:$TAG" >/dev/null
curl -fsS "http://$REGISTRY_PUSH/v2/cvkit-verify/tags/list" | grep -q "\"$TAG\"" ||
  { echo "tag $TAG not in the registry at $REGISTRY_PUSH" >&2; exit 1; }

kubectl --context "$KUBE_CONTEXT" get ns "$NAMESPACE" >/dev/null 2>&1 || kubectl --context "$KUBE_CONTEXT" create ns "$NAMESPACE"
k create configmap cvkit-site-console --from-file=config.toml="$SITE_DIR/console.toml" --dry-run=client -o yaml | k apply -f -

# The shared login: generated once. The password goes from openssl into the Secrets through file descriptors,
# never onto the command line, the terminal or a file.
if ! k get secret cvkit-site-console-login >/dev/null 2>&1; then
  pw=$(openssl rand -base64 30 | tr -d '/+=\n' | cut -c1-28)
  hash=$(printf %s "$pw" | openssl passwd -apr1 -stdin)
  k create secret generic cvkit-site-console-login --from-literal=username="$LOGIN_USER" \
    --from-file=password=<(printf %s "$pw") >/dev/null
  k create secret generic cvkit-site-console-auth --from-file=users=<(printf '%s:%s\n' "$LOGIN_USER" "$hash") >/dev/null
  unset pw hash
  echo "login created for $LOGIN_USER (read it: kubectl --context $KUBE_CONTEXT -n $NAMESPACE get secret cvkit-site-console-login -o jsonpath='{.data.password}' | base64 -d)"
fi

# The verifier ships at replicas 0 (it needs the site's own OpenRouter key first). Keep whatever the site runs
# now, or VERIFY_REPLICAS from site.env, so a redeploy never switches a running verifier off.
VERIFY_REPLICAS=${VERIFY_REPLICAS:-$(k get deploy cvkit-site-verify -o jsonpath='{.spec.replicas}' 2>/dev/null || echo 0)}
grep -v "^#" deploy/k8s-site.yaml | sed -e "s|NAMESPACE|$NAMESPACE|g" -e "s|REGISTRY|$REGISTRY|g" -e "s|IMAGE_TAG|$TAG|g" -e "s|MATCH|$MATCH|g" \
  | k apply -f -
k rollout restart deploy/cvkit-site-console >/dev/null
k scale deploy/cvkit-site-verify --replicas="${VERIFY_REPLICAS:-0}" >/dev/null
k rollout status deploy/cvkit-site-console --timeout=180s
