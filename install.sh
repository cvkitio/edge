#!/bin/sh
# cvkit one-command install (Linux, Docker). See QUICKSTART.md.
#
#   curl -fsSL https://raw.githubusercontent.com/cvkitio/edge/main/install.sh | sh
#
# 1. checks Docker and Docker Compose
# 2. puts compose.yaml in ~/cvkit (or $CVKIT_DIR) and pulls the cvkit-detect image
# 3. plays the bundled demo video until cvkit has detected a few things (at most 3 minutes)
# 4. tells you the one command that finds your own cameras
#
# Options (environment):  CVKIT_DIR=~/cvkit   CVKIT_VERSION=latest   CVKIT_REF=main (where compose.yaml comes from)
#                         CVKIT_SKIP_DEMO=1   CVKIT_DEMO_EVENTS=3    CVKIT_DEMO_SECONDS=180
# It changes nothing outside $CVKIT_DIR apart from Docker: one image, one volume (cvkit-data), and a
# short-lived container named cvkit-demo.
set -eu

DIR=${CVKIT_DIR:-$HOME/cvkit}
IMAGE=${CVKIT_IMAGE:-ghcr.io/cvkitio/cvkit-detect}
VERSION=${CVKIT_VERSION:-latest}
REF=${CVKIT_REF:-main}
RAW=${CVKIT_RAW:-https://raw.githubusercontent.com/cvkitio/edge/$REF}
EVENTS=${CVKIT_DEMO_EVENTS:-3}
SECONDS_MAX=${CVKIT_DEMO_SECONDS:-180}

say() { printf '%s\n' "$*"; }
die() { printf 'cvkit install: %s\n' "$*" >&2; exit 1; }

# -- 1. Docker --------------------------------------------------------------------------------------
command -v docker >/dev/null 2>&1 || die "Docker is not installed. Install it first: https://docs.docker.com/engine/install/"
DOCKER=docker
if ! docker info >/dev/null 2>&1; then
  if command -v sudo >/dev/null 2>&1 && sudo -n docker info >/dev/null 2>&1; then
    DOCKER="sudo docker"
  else
    die "can't talk to Docker. Start it, or add yourself to the docker group (sudo usermod -aG docker \$USER, then log in again)."
  fi
fi
$DOCKER compose version >/dev/null 2>&1 || die "Docker Compose v2 is missing (the 'docker compose' command). https://docs.docker.com/compose/install/"
case "$(uname -m)" in
  x86_64|amd64|aarch64|arm64) ;;
  *) die "cvkit's image is built for x86-64 and arm64; this machine is $(uname -m)." ;;
esac

# -- 2. Files and image -----------------------------------------------------------------------------
mkdir -p "$DIR/cvkit"
if [ -f "$DIR/compose.yaml" ]; then
  say "Keeping your $DIR/compose.yaml."
else
  if command -v curl >/dev/null 2>&1; then fetch() { curl -fsSL "$1"; }
  elif command -v wget >/dev/null 2>&1; then fetch() { wget -qO- "$1"; }
  else die "need curl or wget"; fi
  fetch "$RAW/components/detect/docker/compose.yaml" > "$DIR/compose.yaml.part" || die "couldn't download compose.yaml from $RAW"
  mv "$DIR/compose.yaml.part" "$DIR/compose.yaml"
fi
[ "$VERSION" = latest ] || printf 'CVKIT_VERSION=%s\n' "$VERSION" > "$DIR/.env"
say "Pulling $IMAGE:$VERSION (about 360 MB)..."
$DOCKER pull -q "$IMAGE:$VERSION" >/dev/null || die "couldn't pull $IMAGE:$VERSION"

# -- 3. Demo ----------------------------------------------------------------------------------------
if [ -z "${CVKIT_SKIP_DEMO:-}" ]; then
  say ""
  say "Playing the demo video. Detections appear below as they happen (at most ${SECONDS_MAX}s)."
  $DOCKER rm -f cvkit-demo >/dev/null 2>&1 || true
  # Ctrl+C or any exit during the demo must not leave the demo container running.
  trap '$DOCKER rm -f cvkit-demo >/dev/null 2>&1 || true' EXIT
  trap 'exit 130' INT TERM
  # No volumes and no config: the image plays its bundled demo video. Its NATS port is not published.
  $DOCKER run -d --name cvkit-demo "$IMAGE:$VERSION" >/dev/null
  ( sleep "$SECONDS_MAX"; $DOCKER rm -f cvkit-demo >/dev/null 2>&1 ) &
  killer=$!
  seen=$(mktemp)      # the loop runs in a subshell: it leaves the detection count and detector speed here
  echo "0 ?" > "$seen"
  n=0
  $DOCKER logs -f cvkit-demo 2>&1 | while IFS= read -r line; do
    case "$line" in
      *" demo start "*)
        n=$((n + 1))
        echo "$n ${fps:-?}" > "$seen"
        say "  detected: ${line#* demo start }"
        [ "$n" -ge "$EVENTS" ] && { $DOCKER rm -f cvkit-demo >/dev/null 2>&1; break; } ;;
      *'"tier1_fps": '*)   # the 30 s status line: say it's still working, and how fast the detector runs
        fps=$(printf '%s\n' "$line" | sed -n 's/.*"tier1_fps": \([0-9.]*\).*/\1/p')
        echo "$n ${fps:-?}" > "$seen"
        [ "$n" -eq 0 ] && say "  watching... (detector at ${fps:-?} frames/s, nothing confirmed yet)" ;;
      *Traceback*|*" ERROR "*) say "  $line" ;;
    esac
  done
  kill "$killer" 2>/dev/null || true
  $DOCKER rm -f cvkit-demo >/dev/null 2>&1 || true
  read -r found fps < "$seen"; rm -f "$seen"
  if [ "$found" -eq 0 ]; then
    say ""
    say "No detections in ${SECONDS_MAX}s. The install is fine, but the detector only ran at ${fps} frames/s,"
    say "too slow to follow the people and cars in the demo. This machine is probably busy or short of CPU."
    say "Check with 'top' or 'docker stats', then try the demo again when it's quieter:"
    say "  $DOCKER run --rm $IMAGE:$VERSION"
  fi
fi

# -- 4. Next step -----------------------------------------------------------------------------------
cat <<EOF

cvkit is installed in $DIR.

Watch your own cameras (they must serve RTSP, H.264 or H.265). It scans your network, asks for the
camera login once and keeps it in $DIR/cvkit/cameras.env, readable only by you:

  cd $DIR && $DOCKER compose run --rm cvkit setup
  $DOCKER compose up -d && $DOCKER compose logs -f

Detections then show in the log as they happen, with a summary every 30 s. Stop with:
  cd $DIR && $DOCKER compose down

More: https://github.com/cvkitio/edge/blob/main/QUICKSTART.md
EOF
