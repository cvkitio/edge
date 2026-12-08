#!/usr/bin/env bash
# Linux container image, linux/amd64 and linux/arm64 (arm64 built and tested under QEMU on the build host).
#   release/targets/docker.sh build|test|all
# Artefacts: cvkit-detect-<version>-docker-<arch>.tar.gz (`docker load -i`), plus compose.yaml.
# Nothing is pushed to any registry.
set -euo pipefail
. "$(dirname "$0")/../lib.sh"
ARCHES="${ARCHES:-amd64 arm64}"
TAG="cvkit-detect:$VERSION"

build() {
  for a in $ARCHES; do
    say "docker: build $TAG for linux/$a"
    docker buildx build --platform "linux/$a" -f "$REPO/components/detect/docker/Dockerfile" \
      -t "$TAG-$a" --load "$REPO/components" > "$LOGS/docker-build-$a.txt" 2>&1 \
      || { tail -30 "$LOGS/docker-build-$a.txt"; exit 1; }
    grep -h "elements ok" "$LOGS/docker-build-$a.txt" | tail -1
    docker image inspect "$TAG-$a" --format "{{.Architecture}} {{.Size}} bytes"
    docker tag "$TAG-$a" "$TAG"   # so `docker load` gives users cvkit-detect:<version>
    docker save "$TAG" | gzip -6 > "$OUT/cvkit-detect-$VERSION-docker-$a.tar.gz"
    docker rmi "$TAG" >/dev/null
  done
  cp "$REPO/components/detect/docker/compose.yaml" "$OUT/compose.yaml"
}

test() {
  for a in $ARCHES; do
    say "docker: smoke test linux/$a (demo video -> event on the container's NATS)"
    local name="cvkit-smoke-$a-$$" port
    docker run -d --name "$name" --platform "linux/$a" -p 127.0.0.1::4222 "$TAG-$a" >/dev/null
    port=$(docker port "$name" 4222 | head -1 | cut -d: -f2)
    local ok=0
    timeout 1300 uv run -q --no-project --with "nats-py==2.17.0" python "$REPO/release/smoke.py" \
      --connect "nats://127.0.0.1:$port" --timeout 1200 $( [ "$a" = "$(docker version -f '{{.Server.Arch}}')" ] || echo "--emulated --timeout 400") > "$LOGS/docker-smoke-$a.txt" 2>&1 || ok=$?
    docker logs "$name" > "$LOGS/docker-container-$a.txt" 2>&1
    docker rm -f "$name" >/dev/null
    grep -E "start (person|car|bicycle)|summary" "$LOGS/docker-container-$a.txt" | head -3
    tail -2 "$LOGS/docker-smoke-$a.txt"
    [ "$ok" = 0 ] || exit 1
  done
}

case "${1:-all}" in build) build;; test) test;; all) build; test;; *) echo "usage: $0 build|test|all"; exit 2;; esac
