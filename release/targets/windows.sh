#!/usr/bin/env bash
# Windows x64 bundle: assembled on the build host (a container: wheels for win_amd64, the inspector cross-compiled
# with mingw-w64), then tested on a Windows machine over `ssh $WIN_HOST` the way a user would use it: unzip, run
# the launcher, run the smoke test.
#   release/targets/windows.sh build|test|all
set -euo pipefail
. "$(dirname "$0")/../lib.sh"
ZIP="$OUT/cvkit-detect-$VERSION-windows-x64.zip"
WIN_DIR="${WIN_DIR:-builds/cvkit-release}"   # relative to the Windows user's home

build() {
  say "windows: assemble $(basename "$ZIP")"
  local img; img=$(tools_image linux/amd64)
  docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -e CVKIT_RELEASE_CACHE=/cache -e PIP_CACHE_DIR=/cache/pip \
    -v "$REPO:/repo:ro" -v "$OUT:/out" -v "$CACHE:/cache" "$img" \
    python3 /repo/release/bundle.py --target windows-x64 --out /out/build --version "$VERSION" 2>&1 | tee "$LOGS/windows-build.txt" | tail -3
  mv "$OUT/build/$(basename "$ZIP")" "$ZIP"
  rm -rf "$OUT/build/cvkit-detect-$VERSION-windows-x64"
}

test() {
  say "windows: test on $WIN_HOST"
  ssh -o ConnectTimeout=10 "$WIN_HOST" "New-Item -ItemType Directory -Force '$WIN_DIR' | Out-Null; Remove-Item -Recurse -Force '$WIN_DIR/*' -ErrorAction SilentlyContinue"
  scp -q "$ZIP" "$REPO/release/smoke.py" "$REPO/release/windows-test.ps1" "$WIN_HOST:$WIN_DIR/"
  ssh "$WIN_HOST" powershell -NoProfile -ExecutionPolicy Bypass -File "$WIN_DIR/windows-test.ps1" \
    -Zip "$(basename "$ZIP")" -Name "cvkit-detect-$VERSION-windows-x64" 2>&1 | tee "$LOGS/windows-test.txt"
  grep -q "WINDOWS TEST PASS" "$LOGS/windows-test.txt"
  ssh "$WIN_HOST" "Remove-Item -Recurse -Force '$WIN_DIR/*' -ErrorAction SilentlyContinue"
}

case "${1:-all}" in build) build;; test) test;; all) build; test;; *) echo "usage: $0 build|test|all"; exit 2;; esac
