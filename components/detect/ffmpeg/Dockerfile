# syntax=docker/dockerfile:1.7
# The patched LGPL libavcodec (build.sh) and libemd_mvprobe.so linked against it, for Debian trixie,
# as a tarball that unpacks into /opt/cvkit. Any architecture buildx can run; arm64 for the Pi 5:
#
#   docker buildx build --platform linux/arm64 -f detect/ffmpeg/Dockerfile \
#     --output type=local,dest=out components/                         (context: the components dir)
#
# out/cvkit-hevc-mvs-<arch>.tar.gz holds:
#   opt/cvkit/ffmpeg/lib/libavcodec_cvkit.so.61, libavutil_cvkit.so.59    (rpath: /opt/cvkit/ffmpeg/lib)
#   opt/cvkit/ffmpeg/share/cvkit-ffmpeg/     licence, patches, where the source is
#   opt/cvkit/lib/libemd_mvprobe.so          (rpath: /opt/cvkit/ffmpeg/lib)
# plus the headers and pkg-config files under opt/cvkit/ffmpeg, for building against it.
ARG DEBIAN=debian:trixie-slim

FROM ${DEBIAN} AS ffmpeg
RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential pkg-config nasm curl ca-certificates xz-utils patch \
    && rm -rf /var/lib/apt/lists/*
COPY detect/ffmpeg/build.sh /src/ffmpeg/build.sh
COPY detect/ffmpeg/patches /src/ffmpeg/patches
RUN WORK=/build /src/ffmpeg/build.sh /opt/cvkit/ffmpeg && rm -rf /build

FROM ffmpeg AS probe
COPY emd/include /src/emd/include
COPY emd/src/emd_mvgrid.c emd/src/emd_mvprobe.c /src/emd/src/
ENV PKG_CONFIG_PATH=/opt/cvkit/ffmpeg/lib/pkgconfig
RUN install -d /opt/cvkit/lib && gcc -O2 -std=c11 -D_POSIX_C_SOURCE=200809L -Wall -Wextra -Werror -shared -fPIC \
      -I /src/emd/include /src/emd/src/emd_mvgrid.c /src/emd/src/emd_mvprobe.c \
      $(pkg-config --cflags --libs libavcodec_cvkit libavutil_cvkit) -Wl,-rpath,/opt/cvkit/ffmpeg/lib \
      -lm -pthread -o /opt/cvkit/lib/libemd_mvprobe.so \
    && readelf -d /opt/cvkit/lib/libemd_mvprobe.so | grep -E 'NEEDED.*libavcodec_cvkit'
# Check the result loads and recognises the patch (no Python in this stage: a few lines of C).
RUN printf '%s\n' '#include "emd/mvprobe.h"' '#include <stdio.h>' \
      'int main(void){ int h=emd_mvprobe_codec_supported(EMD_MVCODEC_H265);' \
      ' printf("H.264 %d, H.265 %d\\n", emd_mvprobe_codec_supported(EMD_MVCODEC_H264), h); return !h; }' > /tmp/t.c \
    && gcc -I /src/emd/include /tmp/t.c /opt/cvkit/lib/libemd_mvprobe.so -Wl,-rpath,/opt/cvkit/lib -o /tmp/t && /tmp/t
ARG TARGETARCH
RUN cd / && tar czf /cvkit-hevc-mvs-${TARGETARCH}.tar.gz opt/cvkit/ffmpeg opt/cvkit/lib/libemd_mvprobe.so \
    && sha256sum /cvkit-hevc-mvs-${TARGETARCH}.tar.gz

FROM scratch
COPY --from=probe /cvkit-hevc-mvs-*.tar.gz /
