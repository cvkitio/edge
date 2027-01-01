#!/bin/sh
# Start a local NATS JetStream server (events are stored here; point a hub or the console at it), then
# cvkit-detect with /config/detect.toml. Without a config it runs the bundled demo video.
#
#   docker run ... cvkit-detect                      run (demo until /config/detect.toml exists)
#   docker run -it ... cvkit-detect setup --cidr 192.168.1.0/24    find cameras, ask for their login,
#                                                    write /config/detect.toml and /config/cameras.env
#   docker run ... cvkit-detect discover --cidr ...  print [[camera]] blocks
set -e
PY=/opt/cvkit/venv/bin/python
export CVKIT_CONFIG_DIR=/config CVKIT_DATA_DIR=/data
case "${1:-}" in
  setup|discover|paths) exec "$PY" -m cvkit_detect.cli "$@" ;;
esac
CONF=/config/detect.toml
mkdir -p /data/nats /data/clips
nats-server -js -sd /data/nats -a 0.0.0.0 -p 4222 ${NATS_ARGS:-} &
"$PY" -c "import socket,time
for _ in range(40):
    try: socket.create_connection(('127.0.0.1',4222),0.5).close(); break
    except OSError: time.sleep(0.25)"
# The recent-detections page (cvkit_detect/view.py): 127.0.0.1:8090 unless CVKIT_VIEW_LISTEN says otherwise.
# CVKIT_VIEW=0 turns it off.
if [ "${CVKIT_VIEW:-1}" != 0 ]; then
  "$PY" -m cvkit_detect.view >/dev/null 2>&1 &
fi
if [ ! -f "$CONF" ]; then
  echo "No /config/detect.toml: running the demo video. To watch your cameras, run once:"
  echo "  docker run -it --rm -v <your cvkit dir>:/config cvkit-detect setup --cidr <camera network, e.g. 192.168.1.0/24>"
  exec "$PY" -m cvkit_detect.cli demo "$@"
fi
exec /opt/cvkit/venv/bin/cvkit-detect -c "$CONF" "$@"
