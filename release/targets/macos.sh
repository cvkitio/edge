#!/usr/bin/env bash
# macOS (Apple silicon) bundle: built and tested on a Mac by mac-ci (our Mac CI) (ci/mac/release-macos.sh), at
# a commit that is on GitHub (mac-ci clones it; no GitHub runner is involved). This script starts the
# job, waits for it, and copies the tarball and its result here.
#   release/targets/macos.sh all      (build and test are one Mac job)
set -euo pipefail
. "$(dirname "$0")/../lib.sh"
SHA=$(git -C "$REPO" rev-parse HEAD)
if [ -n "$(git -C "$REPO" status --porcelain --untracked-files=no)" ]; then
  echo "macos: the working tree has uncommitted changes; the Mac builds $SHA from GitHub, without them" >&2
fi
gh api "repos/cvkitio/edge/commits/$SHA" --jq .sha >/dev/null 2>&1 \
  || { echo "macos: push $SHA to GitHub first (mac-ci clones it from there)" >&2; exit 1; }
BASE="${MAC_CI_RESULTS:?set MAC_CI_RESULTS to the mac-ci results folder for edge/release-macos}"
before=$( (ls -d "$BASE"/*-"${SHA:0:7}" 2>/dev/null || true) | wc -l)
say "macos: mac-ci run edge release-macos ${SHA:0:7}"
mac-ci run edge release-macos "$SHA"
deadline=$(( $(date +%s) + ${MAC_TIMEOUT_S:-5400} ))
while :; do
  d=$(ls -dt "$BASE"/*-"${SHA:0:7}" 2>/dev/null | head -1 || true)
  if [ -n "$d" ] && [ "$(ls -d "$BASE"/*-"${SHA:0:7}" | wc -l)" -gt "$before" ] && [ -f "$d/result.json" ]; then break; fi
  [ "$(date +%s)" -lt "$deadline" ] || { echo "macos: timed out waiting for mac-ci (mac-ci status)"; exit 1; }
  sleep 30
done
cat "$d/result.json"
cp "$d/log.txt" "$LOGS/macos-ci-log.txt" 2>/dev/null || true
echo "macos: results in $d"
grep -q '"ok": true' "$d/result.json"
TGZ=$(ls "$d"/ci-out/cvkit-detect-*-macos-arm64.tar.gz)
# The Mac names it by `git describe` at that commit; keep its name so the checksum file matches.
cp "$TGZ" "$OUT/"
cp "$d/ci-out/smoke.txt" "$LOGS/macos-smoke.txt"; cp "$d/ci-out/demo.txt" "$LOGS/macos-demo.txt" 2>/dev/null || true
grep -E "SMOKE|EVENT" "$LOGS/macos-smoke.txt" | cut -c1-300
