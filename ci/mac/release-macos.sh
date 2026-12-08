#!/usr/bin/env bash
# macOS (Apple silicon) release bundle: build it, then install it the way a user does (unpack the tarball
# in a fresh folder), run the launcher and the release smoke test (sample video -> detection event on the
# bundled NATS server). Run by mac-ci on the Mac mini from a clean clone; started by hand from the build host by
# release/targets/macos.sh (`mac-ci run edge release-macos <sha>`), not on every push. No secrets.
# Outputs in ci-out/: the tarball, its .sha256, smoke.txt, demo.txt.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OUT="$ROOT/ci-out"; mkdir -p "$OUT"
cd "$ROOT"
VERSION="${CVKIT_VERSION:-$(git describe --always --tags)}"
export CVKIT_RELEASE_CACHE="$HOME/.cache/cvkit-release"
python3 release/bundle.py --target macos-arm64 --out "$ROOT/build-release" --version "$VERSION" | tee "$OUT/build.txt"
TGZ="cvkit-detect-$VERSION-macos-arm64.tar.gz"
mv "$ROOT/build-release/$TGZ" "$OUT/"
(cd "$OUT" && shasum -a 256 "$TGZ" > "$TGZ.sha256")
rm -rf "$ROOT/build-release"

# install as a user would
T=$(mktemp -d)
tar xzf "$OUT/$TGZ" -C "$T"
B="$T/cvkit-detect-$VERSION-macos-arm64"
du -sh "$B" | tee "$OUT/size.txt"
"$B/cvkit" paths
"$B/python/bin/python3" -I release/smoke.py --bundle "$B" --timeout 600 2>&1 | tee "$OUT/smoke.txt"
grep -q "SMOKE PASS" "$OUT/smoke.txt"

# `./cvkit demo` for 60 s, as a user would try it first
export CVKIT_CONFIG_DIR="$T/config" CVKIT_DATA_DIR="$T/data"
"$B/cvkit" demo > "$OUT/demo.txt" 2>&1 &
PID=$!
sleep 60
kill -TERM "$PID" 2>/dev/null || true
wait "$PID" 2>/dev/null || true
grep -E "start (person|car|bicycle)|summary|provider|CoreML|ERROR|Traceback" "$OUT/demo.txt" | head -20 || true
grep -qE "start (person|car|bicycle)" "$OUT/demo.txt"
rm -rf "$T"
echo "MACOS RELEASE TEST PASS"
