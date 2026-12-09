#!/usr/bin/env bash
# Raspberry Pi OS / Debian trixie arm64 .deb: build (arm64 container under QEMU), lint, install-test.
#   release/targets/deb.sh build|test|all
# The install test runs in a plain arm64 Debian trixie container: no Hailo, so it installs
# python3-onnxruntime and runs the smoke test with the ONNX backend. The Hailo pipeline itself is only
# exercised on a real Pi (see INSTALL.md, "Upgrading the Pi from install.sh").
set -euo pipefail
. "$(dirname "$0")/../lib.sh"
DEBVER="$(sed -n 's/^version = "\(.*\)"/\1/p' "$REPO/components/detect/pyproject.toml")~g$(git -C "$REPO" rev-parse --short HEAD)-1"
DEB="$OUT/cvkit-detect_${DEBVER}_arm64.deb"

build() {
  say "deb: build $DEBVER (arm64)"
  local img; img=$(tools_image linux/arm64)
  docker run --rm --platform linux/arm64 -u "$(id -u):$(id -g)" -e HOME=/tmp \
    -v "$REPO:/repo:ro" -v "$OUT:/out" -v "$CACHE:/cache" "$img" \
    bash /repo/release/deb/mkdeb.sh /repo /out "$DEBVER" /cache
  say "deb: dpkg-deb --info / --contents, lintian"
  docker run --rm --platform linux/arm64 -v "$OUT:/out:ro" "$img" sh -c "
    dpkg-deb --info /out/$(basename "$DEB") && dpkg-deb --contents /out/$(basename "$DEB") &&
    lintian --no-tag-display-limit --suppress-tags-from-file /dev/null /out/$(basename "$DEB") || true" \
    > "$LOGS/deb-inspect.txt" 2>&1
  grep -E "^[EW]: " "$LOGS/deb-inspect.txt" || echo "lintian: no errors or warnings"
}

test() {
  say "deb: install test in debian:trixie arm64 (no Hailo)"
  local model; model="$CACHE/${YOLOX_SHA256_yolox_tiny:0:16}/yolox_tiny.onnx"
  [ -f "$model" ] || { mkdir -p "$(dirname "$model")"; curl -fsSL -o "$model" \
    https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_tiny.onnx; }
  echo "$YOLOX_SHA256_yolox_tiny  $model" | sha256sum -c --quiet -
  docker run --rm --platform linux/arm64 -v "$OUT:/out:ro" -v "$REPO/release:/release:ro" -v "$model:/models/yolox_tiny.onnx:ro" \
    debian:trixie-slim bash -euxc "
      export DEBIAN_FRONTEND=noninteractive
      apt-get update -qq
      apt-get install -y -qq --no-install-recommends /out/$(basename "$DEB") python3-onnxruntime systemd >/dev/null
      getent passwd cvkit; ls -la /etc/cvkit /var/lib/cvkit
      grep -q 'embedded = \"auto\"' /etc/cvkit/detect.toml
      systemd-analyze verify /usr/lib/systemd/system/cvkit-detect.service
      # the admin's config survives a reinstall/upgrade
      echo '# admin edit' >> /etc/cvkit/detect.toml; sum0=\$(sha256sum /etc/cvkit/detect.toml)
      dpkg -i /out/$(basename "$DEB") >/dev/null
      [ \"\$(sha256sum /etc/cvkit/detect.toml)\" = \"\$sum0\" ] && echo 'config preserved across reinstall'
      cvkit paths
      # the motion-vector probe ships and loads (the detector runs without scores if it doesn't)
      PYTHONPATH=/usr/lib/cvkit-detect:/usr/lib/cvkit-detect/vendor python3 -c 'from cvkit_detect import motionvectors as m; m.load_library(); print(\"mvprobe: loaded\")'
      su -s /bin/sh cvkit -c 'cd /var/lib/cvkit && PYTHONPATH=/usr/lib/cvkit-detect/vendor python3 /release/smoke.py --cmd cvkit-detect --model /models/yolox_tiny.onnx \
          --clip /usr/share/cvkit-detect/samples/person-bicycle-car-detection.mp4 --timeout 300 --emulated'
      apt-get remove -y -qq cvkit-detect >/dev/null && test -f /etc/cvkit/detect.toml && echo 'remove keeps /etc/cvkit'
      apt-get purge -y -qq cvkit-detect >/dev/null; test ! -d /var/lib/cvkit && test -f /etc/cvkit/detect.toml && echo 'purge keeps /etc/cvkit, drops /var/lib/cvkit'
    " 2>&1 | tee "$LOGS/deb-install-test.txt" | grep -E "SMOKE|EVENT|preserved|keeps|^cvkit:|config |mvprobe|error|Error" || true
  grep -q "mvprobe: loaded" "$LOGS/deb-install-test.txt" || { echo "mvprobe did not load"; exit 1; }
  grep -q "SMOKE PASS" "$LOGS/deb-install-test.txt"
}

case "${1:-all}" in build) build;; test) test;; all) build; test;; *) echo "usage: $0 build|test|all"; exit 2;; esac
