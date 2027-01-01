#!/usr/bin/env bash
# cvkit-detect tests that need GStreamer (test_shared_site.py and others skipped elsewhere), run on nas01 inside
# an existing cvkit-detect image, with the commit's source mounted read-only. Posts the commit status
# nas01/detect-gst. No GitHub-hosted runner, no secrets in the container, no network for it.
#
#   ci/nas01/detect-gst-tests.sh <sha>     test that commit of cvkitio/edge
#   ci/nas01/detect-gst-tests.sh --poll    test every open PR head (from this repo, never a fork) that has no
#                                          nas01/detect-gst status yet; run by the systemd user timer
#
# While nas01 is busy it posts a pending status "skipped, nas01 busy: <why>" (never a pass) and the next poll
# tries again. Busy means: 1-minute load average above CVKIT_CI_MAX_LOAD (12), or any GitHub Actions runner
# pod (ARC EphemeralRunner: Voxhelm and other builds) running on the k3s context CVKIT_CI_KUBE_CONTEXT (nas01).
# CVKIT_CI_IGNORE_LOAD=1 drops the load test for a one-off run; a running build still stops it.
# The tests run at low priority (nice, idle I/O class, low container CPU shares).
#
# Settings (environment): CVKIT_DETECT_IMAGE (default: the newest cvkit-detect:*-amd64 image),
# CVKIT_CI_STATE (default ~/.local/state/cvkit-ci/detect-gst: logs and the pytest it mounts), CVKIT_CI_REPO
# (cvkitio/edge), CVKIT_CI_TIMEOUT_S (1200).
set -uo pipefail

REPO=${CVKIT_CI_REPO:-cvkitio/edge}
CONTEXT=nas01/detect-gst
STATE=${CVKIT_CI_STATE:-$HOME/.local/state/cvkit-ci/detect-gst}
MAX_LOAD=${CVKIT_CI_MAX_LOAD:-12}
KUBE_CONTEXT=${CVKIT_CI_KUBE_CONTEXT:-nas01}
TIMEOUT_S=${CVKIT_CI_TIMEOUT_S:-1200}
mkdir -p "$STATE/logs"

log() { echo "$(date -u +%FT%TZ) detect-gst: $*"; }

# One run at a time: a poll that finds the previous one still going just leaves.
exec 9>"$STATE/lock"
flock -n 9 || { log "another run is in progress; skipping"; exit 0; }

busy() {   # prints why nas01 is busy and returns 0, or returns 1
  local load runners
  load=$(cut -d' ' -f1 /proc/loadavg)
  if [ "${CVKIT_CI_IGNORE_LOAD:-0}" != 1 ] && awk -v l="$load" -v m="$MAX_LOAD" 'BEGIN { exit !(l > m) }'; then
    echo "load average $load > $MAX_LOAD"; return 0
  fi
  if ! runners=$(kubectl --context "$KUBE_CONTEXT" get ephemeralrunners -A --no-headers 2>/dev/null); then
    echo "can't list runner pods (kubectl --context $KUBE_CONTEXT failed)"; return 0
  fi
  if [ -n "$runners" ]; then
    echo "$(echo "$runners" | wc -l) runner build(s) running: $(echo "$runners" | awk '{print $1 "/" $2}' | paste -sd, -)"
    return 0
  fi
  return 1
}

status() {   # sha state description
  gh api -X POST "repos/$REPO/statuses/$1" -f state="$2" -f context="$CONTEXT" -f description="$3" >/dev/null \
    || log "couldn't post the $2 status for $1"
}

image() {
  if [ -n "${CVKIT_DETECT_IMAGE:-}" ]; then echo "$CVKIT_DETECT_IMAGE"; return; fi
  docker images cvkit-detect --format '{{.Repository}}:{{.Tag}}' | grep -E -- '-amd64$' | head -1
}

pytest_dir() {   # pytest for the image's Python, kept on the host and mounted read-only (the container has no network)
  local py=$1 d="$STATE/pytest-$1"
  if [ ! -f "$d/.ok" ]; then
    rm -rf "$d" && uv pip install -q --python "$py" --target "$d" pytest >&2 && touch "$d/.ok" || return 1
  fi
  echo "$d"
}

run_one() {   # sha
  local sha=$1 why img py pt src out rc summary
  if why=$(busy); then
    log "nas01 busy ($why): not testing $sha now"
    status "$sha" pending "$(printf 'skipped, nas01 busy: %s' "$why" | cut -c1-140)"
    return 0
  fi
  img=$(image)
  if [ -z "$img" ]; then log "no cvkit-detect image on this host"; return 1; fi
  py=$(docker run --rm --entrypoint /opt/cvkit/venv/bin/python "$img" -c 'import sys; print("%d.%d" % sys.version_info[:2])') \
    || { log "can't start $img"; return 1; }
  pt=$(pytest_dir "$py") || { log "couldn't fetch pytest for Python $py"; return 1; }
  src=$(mktemp -d "$STATE/src.XXXXXX")
  out="$STATE/logs/$sha.log"
  if ! gh api "repos/$REPO/tarball/$sha" | tar -xz -C "$src" --strip-components=1; then
    log "couldn't download $sha"; rm -rf "$src"; return 1
  fi
  log "testing $sha in $img (log $out)"
  status "$sha" pending "running in $img"
  nice -n 19 ionice -c 3 timeout "$TIMEOUT_S" docker run --rm --network none --read-only --tmpfs /tmp --cpu-shares 128 \
      --entrypoint /opt/cvkit/venv/bin/python \
      -v "$src:/src:ro" -v "$pt:/pytest:ro" -w /src/components/detect \
      -e PYTHONPATH=/src/components/detect:/pytest -e PYTHONDONTWRITEBYTECODE=1 \
      "$img" -m pytest -q -p no:cacheprovider -rfE tests >"$out" 2>&1
  rc=$?
  rm -rf "$src"
  summary=$(grep -E '^(=+ )?[0-9]+ (passed|failed|error)' "$out" | tail -1 | sed -E 's/^=+ //; s/ =+$//; s/ in [0-9.]+s.*//')
  [ -n "$summary" ] || summary="exit $rc"
  if [ $rc -eq 0 ]; then status "$sha" success "$summary"; else status "$sha" failure "$summary"; fi
  log "$sha: $summary"
}

has_status() {   # sha: 0 when nas01/detect-gst already has a final state for it
  gh api "repos/$REPO/commits/$1/statuses" --jq ".[] | select(.context == \"$CONTEXT\" and .state != \"pending\") | .state" \
    2>/dev/null | grep -q .
}

case "${1:-}" in
  --poll)
    # open PRs whose head branch is in this repo (fork code never runs here)
    gh pr list -R "$REPO" --state open --limit 100 \
        --json headRefOid,headRepositoryOwner,isCrossRepository \
        --jq '.[] | select(.isCrossRepository | not) | .headRefOid' |
      while read -r sha; do
        has_status "$sha" && continue
        run_one "$sha"
      done
    ;;
  [0-9a-f]*) run_one "$1" ;;
  *) sed -n '2,18p' "$0"; exit 2 ;;
esac
