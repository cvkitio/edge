#!/usr/bin/env bash
# Build the cvkit-detect .deb for Raspberry Pi OS / Debian trixie (arm64). Runs inside the arm64 tools
# container (release/tools.Dockerfile) from release/targets/deb.sh:
#   mkdeb.sh <repo (read-only)> <out dir> <deb version> <cache dir>
# The package installs cvkit-detect (pure Python) under /usr/lib/cvkit-detect, vendored nats-py, the
# Tier 0 inspector library, a nats-server binary (used only when nothing else serves NATS), the sample
# video and a systemd unit. GStreamer, OpenCV, PyAV and the Hailo runtime come from the OS as dependencies.
set -euo pipefail
REPO=$1 OUT=$2 DEBVER=$3 CACHE=$4
. "$REPO/release/pins.env"
ARCH=$(dpkg --print-architecture)
PKG=$(mktemp -d)/cvkit-detect
fetch() {   # url sha256 name -> path in its own cache dir
  local d="$CACHE/${2:0:16}" f
  mkdir -p "$d"; f="$d/$3"
  if [ ! -f "$f" ] || ! echo "$2  $f" | sha256sum -c --quiet - 2>/dev/null; then
    curl -fsSL -o "$f.part" "$1"; echo "$2  $f.part" | sha256sum -c --quiet -; mv "$f.part" "$f"
  fi
  echo "$f"
}
L=$PKG/usr/lib/cvkit-detect
install -d "$L/vendor" "$PKG/usr/bin" "$PKG/usr/lib/systemd/system" "$PKG/usr/share/cvkit-detect/samples" \
  "$PKG/usr/share/doc/cvkit-detect" "$PKG/DEBIAN"

# cvkit-detect itself
cp -r "$REPO/components/detect/cvkit_detect" "$L/"
find "$L" -name __pycache__ -prune -exec rm -rf {} +
# nats-py (Apache-2.0): Debian has no package for it
W=$(fetch "https://files.pythonhosted.org/packages/py3/n/nats-py/nats_py-${NATSPY_VERSION}-py3-none-any.whl" \
  "$NATSPY_WHEEL_SHA256" "nats_py-${NATSPY_VERSION}-py3-none-any.whl")
(cd "$L/vendor" && unzip -q "$W" 'nats/*' && find . -name '*.pyc' -delete)
# Tier 0 inspector
gcc -O2 -shared -fPIC -Wl,-z,relro,-z,now -I "$REPO/components/emd/include" "$REPO/components/emd/src/emd_inspector.c" \
  -lm -o "$L/libemd_inspector.so"
strip --strip-unneeded "$L/libemd_inspector.so"
chmod 0644 "$L/libemd_inspector.so"
# Motion-vector probe, linked dynamically against the distribution's libavcodec (the same one python3-av uses)
gcc -O2 -std=c11 -D_POSIX_C_SOURCE=200809L -shared -fPIC -Wl,-z,relro,-z,now -I "$REPO/components/emd/include" \
  "$REPO/components/emd/src/emd_mvgrid.c" "$REPO/components/emd/src/emd_mvprobe.c" \
  $(pkg-config --cflags --libs libavcodec libavutil) -lm -pthread -o "$L/libemd_mvprobe.so"
strip --strip-unneeded "$L/libemd_mvprobe.so"
chmod 0644 "$L/libemd_mvprobe.so"
# nats-server (Apache-2.0)
NS=$(eval echo "\$NATS_SHA256_linux_$ARCH")
T=$(fetch "https://github.com/nats-io/nats-server/releases/download/v${NATS_VERSION}/nats-server-v${NATS_VERSION}-linux-${ARCH}.tar.gz" \
  "$NS" "nats-server-linux-$ARCH.tar.gz")
tar xzf "$T" -C "$L" --strip-components=1 --wildcards '*/nats-server'
# sample video (CC-BY 4.0) and the example config pointing at it, with a self-started NATS server
S=$(fetch "https://raw.githubusercontent.com/intel-iot-devkit/sample-videos/${SAMPLE_COMMIT}/person-bicycle-car-detection.mp4" \
  "$SAMPLE_SHA256" person-bicycle-car-detection.mp4)
install -m 0644 "$S" "$PKG/usr/share/cvkit-detect/samples/"
sed -e 's|/var/lib/cvkit/samples/person-bicycle-car-detection.mp4|/usr/share/cvkit-detect/samples/person-bicycle-car-detection.mp4|' \
    "$REPO/components/detect/config.example.toml" > "$PKG/usr/share/cvkit-detect/detect.toml.example"
grep -q '^embedded = "auto"' "$PKG/usr/share/cvkit-detect/detect.toml.example"

# launchers
cat > "$PKG/usr/bin/cvkit-detect" <<'EOF'
#!/bin/sh
export PYTHONPATH=/usr/lib/cvkit-detect:/usr/lib/cvkit-detect/vendor
exec /usr/bin/python3 -m cvkit_detect "$@"
EOF
cat > "$PKG/usr/bin/cvkit-discover" <<'EOF'
#!/bin/sh
export PYTHONPATH=/usr/lib/cvkit-detect:/usr/lib/cvkit-detect/vendor
exec /usr/bin/python3 -m cvkit_detect.discover "$@"
EOF
cat > "$PKG/usr/bin/cvkit" <<'EOF'
#!/bin/sh
# cvkit setup | discover | paths, for the system service: writes /etc/cvkit/detect.toml and cameras.env.
export PYTHONPATH=/usr/lib/cvkit-detect:/usr/lib/cvkit-detect/vendor
export CVKIT_CONFIG_DIR=/etc/cvkit CVKIT_DATA_DIR=/var/lib/cvkit CVKIT_SERVICE=cvkit-detect
[ -e /dev/hailo0 ] && export CVKIT_BACKEND=hailo
case "${1:-}" in setup|discover|paths) ;; *) echo "usage: sudo cvkit setup|discover|paths   (the service runs as cvkit-detect.service)"; exit 2;; esac
exec /usr/bin/python3 -m cvkit_detect.cli "$@"
EOF
chmod 0755 "$PKG/usr/bin/"*
install -m 0644 "$REPO/release/deb/cvkit-detect.service" "$PKG/usr/lib/systemd/system/"
# nats-server is upstream's Go release binary: statically linked and shipped as built (checksum-pinned).
install -d "$PKG/usr/share/lintian/overrides"
cat > "$PKG/usr/share/lintian/overrides/cvkit-detect" <<'EOF2'
cvkit-detect: statically-linked-binary [usr/lib/cvkit-detect/nats-server]
cvkit-detect: unstripped-binary-or-object [usr/lib/cvkit-detect/nats-server]
cvkit-detect: no-manual-page [usr/bin/*]
EOF2

# docs: copyright (DEP-5) and changelog
cat > "$PKG/usr/share/doc/cvkit-detect/copyright" <<EOF
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: cvkit-detect
Source: https://github.com/cvkitio/edge

Files: *
Copyright: 2026 Andrew Sinclair
License: MIT

Files: usr/lib/cvkit-detect/vendor/nats/*
Copyright: The NATS Authors
License: Apache-2.0
Comment: nats-py ${NATSPY_VERSION}

Files: usr/lib/cvkit-detect/nats-server
Copyright: The NATS Authors
License: Apache-2.0
Comment: nats-server ${NATS_VERSION}, https://github.com/nats-io/nats-server

Files: usr/share/cvkit-detect/samples/*
Copyright: Intel Corporation (Intel IoT DevKit sample-videos)
License: CC-BY-4.0
Comment: https://github.com/intel-iot-devkit/sample-videos commit ${SAMPLE_COMMIT}, unmodified.

License: MIT
$(sed 's/^$/./; s/^/ /' "$REPO/LICENSE")

License: Apache-2.0
 On Debian systems, the full text of the Apache License 2.0 is in
 /usr/share/common-licenses/Apache-2.0.

License: CC-BY-4.0
 Creative Commons Attribution 4.0 International: https://creativecommons.org/licenses/by/4.0/legalcode
EOF
install -m 0644 "$REPO/components/detect/THIRD_PARTY_NOTICES.md" "$PKG/usr/share/doc/cvkit-detect/"
printf 'cvkit-detect (%s) trixie; urgency=medium\n\n  * Release build from %s.\n\n -- Andrew Sinclair <noreply@cvkit.net>  %s\n' \
  "$DEBVER" "$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo source)" "$(date -R)" \
  | gzip -9n > "$PKG/usr/share/doc/cvkit-detect/changelog.Debian.gz"

# maintainer scripts: deb-systemd-helper fragments in place of #DEBHELPER#
UNIT=cvkit-detect.service
POSTINST_SYSTEMD="if [ \"\$1\" = configure ] || [ \"\$1\" = abort-upgrade ] || [ \"\$1\" = abort-deconfigure ] || [ \"\$1\" = abort-remove ]; then
  if deb-systemd-helper debian-installed $UNIT; then deb-systemd-helper unmask $UNIT >/dev/null || true
    if deb-systemd-helper --quiet was-enabled $UNIT; then deb-systemd-helper enable $UNIT >/dev/null || true; fi
  else deb-systemd-helper enable $UNIT >/dev/null || true; fi
  if [ -d /run/systemd/system ]; then systemctl --system daemon-reload >/dev/null || true
    if [ -n \"\$2\" ]; then deb-systemd-invoke restart $UNIT >/dev/null || true
    else deb-systemd-invoke start $UNIT >/dev/null || true; fi
  fi
fi"
PRERM_SYSTEMD="if [ -d /run/systemd/system ] && [ \"\$1\" = remove ]; then deb-systemd-invoke stop $UNIT >/dev/null || true; fi"
POSTRM_SYSTEMD="if [ -d /run/systemd/system ]; then systemctl --system daemon-reload >/dev/null || true; fi
if [ \"\$1\" = remove ] && command -v deb-systemd-helper >/dev/null; then deb-systemd-helper mask $UNIT >/dev/null || true; fi
if [ \"\$1\" = purge ] && command -v deb-systemd-helper >/dev/null; then deb-systemd-helper purge $UNIT >/dev/null || true; deb-systemd-helper unmask $UNIT >/dev/null || true; fi"
for s in postinst prerm postrm; do
  case $s in postinst) frag=$POSTINST_SYSTEMD;; prerm) frag=$PRERM_SYSTEMD;; postrm) frag=$POSTRM_SYSTEMD;; esac
  awk -v f="$frag" '{ if ($0 == "#DEBHELPER#") print f; else print }' "$REPO/release/deb/$s" > "$PKG/DEBIAN/$s"
  chmod 0755 "$PKG/DEBIAN/$s"
done

SIZE=$(du -sk --exclude=DEBIAN "$PKG" | cut -f1)
cat > "$PKG/DEBIAN/control" <<EOF
Package: cvkit-detect
Version: $DEBVER
Architecture: $ARCH
Maintainer: Andrew Sinclair <noreply@cvkit.net>
Installed-Size: $SIZE
Depends: python3 (>= 3.11), python3-gi, gir1.2-gstreamer-1.0, gir1.2-gst-plugins-base-1.0, gstreamer1.0-plugins-base, gstreamer1.0-plugins-good, gstreamer1.0-plugins-bad, gstreamer1.0-libav, python3-numpy, python3-opencv, python3-av, libavcodec61 | libavcodec-extra61, libavutil59, adduser, libc6 (>= 2.34)
Recommends: hailo-all
Suggests: python3-onnxruntime
Section: video
Priority: optional
Homepage: https://github.com/cvkitio/edge
Description: camera object detection with a Hailo AI HAT, events on NATS JetStream
 cvkit-detect watches IP cameras (RTSP, H.264/H.265). A cheap motion gate
 runs on every compressed stream; frames are decoded and run through YOLO
 (on a Hailo-8/8L, or ONNX Runtime) only where something moves. People,
 vehicles and animals are published as events with snapshots on a local
 NATS JetStream server.
 .
 Recommends hailo-all (Raspberry Pi OS) for the Hailo AI HAT. Without it, set
 model.backend = "onnx" and install python3-onnxruntime.
EOF
mkdir -p "$OUT"
DEB="$OUT/cvkit-detect_${DEBVER}_${ARCH}.deb"
fakeroot dpkg-deb --root-owner-group -Zxz --build "$PKG" "$DEB" >/dev/null
echo "$DEB"
