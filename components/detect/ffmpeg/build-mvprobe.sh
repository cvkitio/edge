#!/usr/bin/env bash
# Build libemd_mvprobe.so against the patched LGPL libavcodec that build.sh installed, and check it.
#
#   components/detect/ffmpeg/build-mvprobe.sh EMD_DIR [FFMPEG_PREFIX] [OUT]
#     EMD_DIR        components/emd (needs include/ and src/emd_mvgrid.c, src/emd_mvprobe.c)
#     FFMPEG_PREFIX  where build.sh installed (default /opt/cvkit/ffmpeg)
#     OUT            the library to write (default /opt/cvkit/lib/libemd_mvprobe.so)
#
# One recipe for every place the probe ships with cvkit's libavcodec: the /opt/cvkit tarball for the Pi
# (ffmpeg/Dockerfile) and the cvkit-detect container image (docker/Dockerfile). The probe links
# libavcodec_cvkit dynamically, with an rpath to FFMPEG_PREFIX/lib, and is never linked into `emd`.
# The script stops unless the result loads and its libavcodec exports H.265 motion vectors.
set -euo pipefail
EMD=$1
PREFIX=${2:-/opt/cvkit/ffmpeg}
OUT=${3:-/opt/cvkit/lib/libemd_mvprobe.so}
CC=${CC:-gcc}
export PKG_CONFIG_PATH="$PREFIX/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"

install -d "$(dirname "$OUT")"
# shellcheck disable=SC2046
"$CC" -O2 -std=c11 -D_POSIX_C_SOURCE=200809L -Wall -Wextra -Werror -shared -fPIC -Wl,-z,relro,-z,now \
  -I "$EMD/include" "$EMD/src/emd_mvgrid.c" "$EMD/src/emd_mvprobe.c" \
  $(pkg-config --cflags --libs libavcodec_cvkit libavutil_cvkit) -Wl,-rpath,"$PREFIX/lib" \
  -lm -pthread -o "$OUT"
readelf -d "$OUT" | grep -qE 'NEEDED.*libavcodec_cvkit' || { echo "$OUT does not link libavcodec_cvkit"; exit 1; }

# It loads, and recognises the patch (a few lines of C: no Python needed where this runs).
t=$(mktemp -d)
cat > "$t/t.c" <<'EOF'
#include "emd/mvprobe.h"
#include <stdio.h>
int main(void) {
    char lib[128];
    emd_mvprobe_libav(lib, sizeof lib);
    int h264 = emd_mvprobe_codec_supported(EMD_MVCODEC_H264), h265 = emd_mvprobe_codec_supported(EMD_MVCODEC_H265);
    printf("mvprobe: %s; H.264 %s, H.265 %s\n", lib, h264 ? "yes" : "no", h265 ? "yes" : "no");
    return !(h264 && h265);
}
EOF
"$CC" -I "$EMD/include" "$t/t.c" "$OUT" -Wl,-rpath,"$(dirname "$OUT")" -o "$t/t"
"$t/t"
rm -rf "$t"
