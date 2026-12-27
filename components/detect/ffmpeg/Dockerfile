# syntax=docker/dockerfile:1.7
# The patched LGPL libavcodec (build.sh) and libemd_mvprobe.so linked against it (build-mvprobe.sh), for
# Debian trixie, as a tarball that unpacks into /opt/cvkit (the cvkit-detect image builds the same two
# with the same scripts: detect/docker/Dockerfile). Any architecture buildx can run; arm64 for the Pi 5:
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
RUN WORK=/build bash /src/ffmpeg/build.sh /opt/cvkit/ffmpeg && rm -rf /build

FROM ffmpeg AS probe
COPY emd/include /src/emd/include
COPY emd/src/emd_mvgrid.c emd/src/emd_mvprobe.c /src/emd/src/
COPY detect/ffmpeg/build-mvprobe.sh /src/ffmpeg/build-mvprobe.sh
# Builds the probe against libavcodec_cvkit and checks it loads and exports H.265 motion vectors.
RUN bash /src/ffmpeg/build-mvprobe.sh /src/emd /opt/cvkit/ffmpeg /opt/cvkit/lib/libemd_mvprobe.so
ARG TARGETARCH
RUN cd / && tar czf /cvkit-hevc-mvs-${TARGETARCH}.tar.gz opt/cvkit/ffmpeg opt/cvkit/lib/libemd_mvprobe.so \
    && sha256sum /cvkit-hevc-mvs-${TARGETARCH}.tar.gz

FROM scratch
COPY --from=probe /cvkit-hevc-mvs-*.tar.gz /
