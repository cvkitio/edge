#!/bin/sh
# Start a local NATS JetStream server (events are stored here; point a hub or the console at it), then
# cvkit-detect. Uses /config/detect.toml; without one it prints how to start.
set -e
CONF=/config/detect.toml
[ -f "$CONF" ] || { echo "No /config/detect.toml. Copy /opt/cvkit/detect.example.toml there, add your cameras, restart:"; echo "  docker cp cvkit:/opt/cvkit/detect.example.toml ./cvkit/detect.toml"; exit 2; }
mkdir -p /data/nats /data/clips
nats-server -js -sd /data/nats -a 0.0.0.0 -p 4222 ${NATS_ARGS:-} &
/opt/cvkit/venv/bin/python -c "import socket,time
for _ in range(40):
    try: socket.create_connection(('127.0.0.1',4222),0.5).close(); break
    except OSError: time.sleep(0.25)"
exec /opt/cvkit/venv/bin/cvkit-detect -c "$CONF" "$@"
