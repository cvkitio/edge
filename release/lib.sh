# Shared settings for release/build.sh and release/targets/*.sh (sourced, not run).
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="${VERSION:-$(git -C "$REPO" describe --always --dirty --tags 2>/dev/null || echo dev)}"
VERSION="${VERSION#v}"
OUT="${OUT:-$REPO/dist/$VERSION}"
CACHE="${CVKIT_RELEASE_CACHE:-$HOME/.cache/cvkit-release}"
LOGS="$OUT/logs"
# Local machine names come from the environment (or release/local.env, not committed), never from the repo.
[ -f "$REPO/release/local.env" ] && . "$REPO/release/local.env"
WIN_HOST="${WIN_HOST:-win11}"
mkdir -p "$OUT" "$LOGS" "$CACHE"
# shellcheck disable=SC1091
. "$REPO/release/pins.env"
say() { printf '\n== %s\n' "$*"; }
tools_image() {   # Debian trixie with the cross tools the bundle and .deb builds need ($1 = platform)
  local plat=${1:-linux/amd64} tag="cvkit-release-tools:${1##*/}"
  [ "${1:-}" = "" ] && tag=cvkit-release-tools:amd64
  docker buildx build -q --platform "$plat" --load -t "$tag" -f "$REPO/release/tools.Dockerfile" "$REPO/release" >/dev/null
  echo "$tag"
}
