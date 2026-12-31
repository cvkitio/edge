#!/usr/bin/env bash
# Linux container image, linux/amd64 and linux/arm64 (arm64 built and tested under QEMU on the build host).
#   release/targets/docker.sh build|test|all|push
# Artefacts: cvkit-detect-<version>-docker-<arch>.tar.gz (`docker load -i`), plus compose.yaml.
# Nothing is pushed unless asked: `push` (or PUSH=1 with all) sends the tested images to GitHub Container Registry
# as ghcr.io/cvkitio/cvkit-detect:<version>-<arch> plus a multi-arch :<version> (and :latest with LATEST=1).
# Needs `docker login ghcr.io` with a token that has write:packages.
# The image carries cvkit's patched LGPL libavcodec for H.265 motion vectors, built by
# components/detect/ffmpeg/build.sh, the same script as the Pi's /opt/cvkit tarball.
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
    grep -hE "elements ok|motion vectors ok|^License: " "$LOGS/docker-build-$a.txt" | sed 's/^#[0-9]* [0-9.]* //' | sort -u
    docker image inspect "$TAG-$a" --format "{{.Architecture}} {{.Size}} bytes"
    docker tag "$TAG-$a" "$TAG"   # so `docker load` gives users cvkit-detect:<version>
    docker save "$TAG" | gzip -6 > "$OUT/cvkit-detect-$VERSION-docker-$a.tar.gz"
    docker rmi "$TAG" >/dev/null
  done
  cp "$REPO/components/detect/docker/compose.yaml" "$OUT/compose.yaml"
}

test() {
  for a in $ARCHES; do
    say "docker: motion-vector probe on H.264 and H.265 clips, linux/$a"
    docker run --rm --platform "linux/$a" --entrypoint /opt/cvkit/venv/bin/python \
      -v "$REPO/components/emd/tests/fixtures/mvprobe:/clips:ro" -v "$REPO/release/mvprobe_check.py:/mvprobe_check.py:ro" \
      "$TAG-$a" /mvprobe_check.py /clips/walker_320x180.h264 /clips/walker_320x180.h265 \
      > "$LOGS/docker-mvprobe-$a.txt" 2>&1 || { cat "$LOGS/docker-mvprobe-$a.txt"; exit 1; }
    grep -E "motion vectors:|MVPROBE" "$LOGS/docker-mvprobe-$a.txt"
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

push() {
  local repo="${IMAGE_REPO:-ghcr.io/cvkitio/cvkit-detect}" refs=()
  for a in $ARCHES; do
    docker image inspect "$TAG-$a" >/dev/null || { echo "no $TAG-$a: build and test first" >&2; exit 1; }
    say "docker: push $repo:$VERSION-$a"
    docker tag "$TAG-$a" "$repo:$VERSION-$a"
    docker push -q "$repo:$VERSION-$a"
    refs+=("$repo:$VERSION-$a")
  done
  docker buildx imagetools create -t "$repo:$VERSION" "${refs[@]}"
  if [ "${LATEST:-0}" = 1 ]; then docker buildx imagetools create -t "$repo:latest" "${refs[@]}"; fi
  docker buildx imagetools inspect "$repo:$VERSION" | head -12
}

case "${1:-all}" in
  build) build;; test) test;; push) push;;
  all) build; test; if [ "${PUSH:-0}" = 1 ]; then push; fi;;
  *) echo "usage: $0 build|test|all|push"; exit 2;;
esac
