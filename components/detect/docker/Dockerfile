# syntax=docker/dockerfile:1.7
# cvkit-detect for any Linux machine (x86-64 or arm64): no Hailo needed. Tier 0 motion gate + ONNX Runtime
# detector (CPU by default) + a local NATS JetStream server, in one container.
#
#   docker build -f detect/docker/Dockerfile -t cvkit-detect components/      (context: the components dir)
#   docker run -d --name cvkit -v ./cvkit:/config -v cvkit-data:/data -p 4222:4222 cvkit-detect
#
# /config/detect.toml is your config (see detect/docker/detect.toml); without one, the container runs
# the bundled demo video. /data holds the NATS store and clips. Models: Apache-2.0 YOLOX in /opt/cvkit/models.
#
# Licences: nothing GPL is in the image.
# - Debian's FFmpeg is a GPL build (it links x264/x265), so the image builds its own LGPL FFmpeg with only
#   the H.264/H.265 decoders, and gst-libav and PyAV against it.
# - The motion-vector probe runs on a second LGPL libavcodec, cvkit's patched one with HEVC motion-vector
#   export (libavcodec_cvkit.so.61), built by the same scripts as the Pi's /opt/cvkit tarball:
#   detect/ffmpeg/build.sh and build-mvprobe.sh. Its licence, patches and source are in
#   /opt/cvkit/ffmpeg/share/cvkit-ffmpeg.
# - Only the GStreamer plugins the pipeline uses are copied out of plugins-good/-bad (all LGPL). Installing
#   those packages whole would pull in GPL plugins and libraries (faad, dts, mpeg2enc) the pipeline never uses.
# Multi-arch: release/targets/docker.sh builds linux/amd64 and linux/arm64 (QEMU) with buildx.

ARG DEBIAN=debian:trixie-slim

# ---- LGPL FFmpeg (decoders only) + gst-libav + PyAV -----------------------------------------------------
FROM ${DEBIAN} AS av
ARG FFMPEG_VERSION=7.1.5
ARG FFMPEG_SHA256=de668509caf9e35e3cd162473441fdb29538c6d96ed080292b3cf9e6fc5d558f
ARG GSTLIBAV_VERSION=1.26.2
ARG GSTLIBAV_SHA256=2eceba9cae4c495bb4ea134c27f010356036f1fa1972db5f54833f5f6c9f8db0
ARG PYAV_VERSION=14.2.0
ARG PYAV_SHA256=132b5d52ca262b97b0356e8f48cbbe54d0ac232107a722ab8cc8c0c19eafa17b
RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential pkg-config nasm curl ca-certificates xz-utils meson ninja-build \
      libgstreamer1.0-dev libgstreamer-plugins-base1.0-dev python3-dev python3-venv \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
RUN curl -fsSL -o ffmpeg.tar.xz https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz \
    && echo "${FFMPEG_SHA256}  ffmpeg.tar.xz" | sha256sum -c - \
    && curl -fsSL -o gst-libav.tar.xz https://gstreamer.freedesktop.org/src/gst-libav/gst-libav-${GSTLIBAV_VERSION}.tar.xz \
    && echo "${GSTLIBAV_SHA256}  gst-libav.tar.xz" | sha256sum -c - \
    && tar xf ffmpeg.tar.xz && tar xf gst-libav.tar.xz
# No --enable-gpl, no --enable-nonfree: an LGPL-2.1 build. Libraries only, shared. Same release as
# detect/ffmpeg/build.sh (which builds the probe's patched copy below), unpatched.
# mpeg1video is there only for what it pulls in: h264dec exports motion vectors (+export_mvs, checked
# through PyAV at the end of this file) only when CONFIG_MPEGVIDEODEC is set, and no H.264/H.265 option
# sets it.
RUN cd ffmpeg-${FFMPEG_VERSION} && ./configure --prefix=/opt/cvkit/ffmpeg \
      --disable-everything --disable-programs --disable-doc --disable-static --enable-shared \
      --disable-autodetect --disable-network --enable-pic \
      --enable-decoder=h264,hevc,mpeg1video --enable-parser=h264,hevc --enable-demuxer=h264,hevc,mov \
      --enable-bsf=h264_mp4toannexb,hevc_mp4toannexb --enable-protocol=file,pipe \
      --enable-swscale --enable-swresample --enable-avfilter --enable-filter=buffer,buffersink,format,scale,null \
      --enable-avdevice --enable-indev=lavfi \
    && grep -E '^#define CONFIG_GPL 0' config.h && grep -E '^#define CONFIG_NONFREE 0' config.h \
    && grep -E '^#define CONFIG_MPEGVIDEODEC 1' config.h \
    && make -j"$(nproc)" && make install
ENV PKG_CONFIG_PATH=/opt/cvkit/ffmpeg/lib/pkgconfig
RUN cd gst-libav-${GSTLIBAV_VERSION} && meson setup build --prefix=/opt/cvkit/gst --libdir=lib --buildtype=release \
      -Ddoc=disabled -Dtests=disabled -Dc_link_args=-Wl,-rpath,/opt/cvkit/ffmpeg/lib \
    && ninja -C build && ninja -C build install
RUN python3 -m venv /opt/cvkit/pyav && curl -fsSL -o av.tar.gz \
      https://files.pythonhosted.org/packages/source/a/av/av-${PYAV_VERSION}.tar.gz \
    && echo "${PYAV_SHA256}  av.tar.gz" | sha256sum -c - \
    && /opt/cvkit/pyav/bin/pip install --no-cache-dir "cython>=3.0.11,<4" setuptools \
    && LDFLAGS=-Wl,-rpath,/opt/cvkit/ffmpeg/lib /opt/cvkit/pyav/bin/pip wheel --no-build-isolation --no-deps \
         -w /wheels ./av.tar.gz

# ---- cvkit's patched LGPL libavcodec (H.264 + HEVC motion vectors) and the motion-vector probe ----------
# The same recipe as the Pi's /opt/cvkit tarball (detect/ffmpeg/Dockerfile): FFmpeg pinned by sha256,
# detect/ffmpeg/patches applied, LGPL-only configure checked against config.h, then libemd_mvprobe.so
# linked to it, which build-mvprobe.sh refuses unless it loads and reports H.265 motion vectors.
FROM ${DEBIAN} AS mvs
RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential pkg-config nasm curl ca-certificates xz-utils patch \
    && rm -rf /var/lib/apt/lists/*
COPY detect/ffmpeg/build.sh detect/ffmpeg/build-mvprobe.sh /src/ffmpeg/
COPY detect/ffmpeg/patches /src/ffmpeg/patches
RUN WORK=/build bash /src/ffmpeg/build.sh /opt/cvkit/ffmpeg && rm -rf /build
COPY emd/include /src/emd/include
COPY emd/src/emd_mvgrid.c emd/src/emd_mvprobe.c /src/emd/src/
RUN bash /src/ffmpeg/build-mvprobe.sh /src/emd /opt/cvkit/ffmpeg /opt/cvkit/lib/libemd_mvprobe.so \
    && mkdir -p /out/opt/cvkit/ffmpeg/lib /out/opt/cvkit/lib \
    && cp -a /opt/cvkit/ffmpeg/lib/libavcodec_cvkit.so* /opt/cvkit/ffmpeg/lib/libavutil_cvkit.so* /out/opt/cvkit/ffmpeg/lib/ \
    && cp -a /opt/cvkit/ffmpeg/share /out/opt/cvkit/ffmpeg/ && cp -a /opt/cvkit/lib/libemd_mvprobe.so /out/opt/cvkit/lib/

# ---- GStreamer plugins the pipeline uses, copied out of the Debian packages ------------------------------
FROM ${DEBIAN} AS gstplugins
RUN apt-get update && cd /tmp && apt-get download gstreamer1.0-plugins-good gstreamer1.0-plugins-bad \
    && for d in *.deb; do dpkg-deb -x "$d" /x; done \
    && mkdir -p /out && for p in rtsp rtp rtpmanager udp isomp4 matroska jpeg videoparsersbad; do \
         cp /x/usr/lib/*/gstreamer-1.0/libgst$p.so /out/; done

# ---- inspector (Tier 0) and nats-server -----------------------------------------------------------------
FROM ${DEBIAN} AS native
ARG TARGETARCH
ARG NATS_VERSION=2.15.3
ARG NATS_SHA256_amd64=32e18c1e78d7ef4f86e483070eef3abb2647c3d4d67e29668077c7ad81da0797
ARG NATS_SHA256_arm64=4a2088b3ec7103bf79d6484f55e80ab5d10204811d9ae6f7a33e8544d98dd45d
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY emd/src/emd_inspector.c /src/emd_inspector.c
COPY emd/include /src/include
RUN gcc -O2 -shared -fPIC -I /src/include /src/emd_inspector.c -lm -o /libemd_inspector.so
RUN case "$TARGETARCH" in amd64) S=$NATS_SHA256_amd64;; arm64) S=$NATS_SHA256_arm64;; *) echo "no nats-server pin for $TARGETARCH"; exit 1;; esac \
    && curl -fsSL -o /nats.tgz https://github.com/nats-io/nats-server/releases/download/v${NATS_VERSION}/nats-server-v${NATS_VERSION}-linux-${TARGETARCH}.tar.gz \
    && echo "$S  /nats.tgz" | sha256sum -c - && mkdir /nats && tar xzf /nats.tgz -C /nats --strip-components=1

# ---- runtime --------------------------------------------------------------------------------------------
FROM ${DEBIAN}
LABEL org.opencontainers.image.source="https://github.com/cvkitio/edge" \
      org.opencontainers.image.description="cvkit-detect: camera object detection to NATS JetStream"
ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1 CVKIT_EMD_INSPECTOR=/opt/cvkit/lib/libemd_inspector.so \
    GST_PLUGIN_PATH=/opt/cvkit/gst/lib/gstreamer-1.0:/opt/cvkit/gst/plugins
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 python3-venv python3-gi gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 \
      gstreamer1.0-plugins-base libgstreamer-plugins-bad1.0-0 libjpeg62-turbo ca-certificates tini \
    && rm -rf /var/lib/apt/lists/* /usr/share/doc/*/changelog* /usr/share/man
COPY --from=av /opt/cvkit/ffmpeg/lib /opt/cvkit/ffmpeg/lib
# The image has no other libav*: make ours the system copy (RUNPATH alone doesn't cover libav*'s own deps).
RUN echo /opt/cvkit/ffmpeg/lib > /etc/ld.so.conf.d/cvkit-ffmpeg.conf && ldconfig
COPY --from=av /opt/cvkit/gst/lib/gstreamer-1.0 /opt/cvkit/gst/lib/gstreamer-1.0
COPY --from=av /wheels /tmp/wheels
COPY --from=gstplugins /out /opt/cvkit/gst/plugins
COPY --from=native /libemd_inspector.so /opt/cvkit/lib/libemd_inspector.so
COPY --from=mvs /out/ /
COPY --from=native /nats/nats-server /usr/local/bin/nats-server
COPY --from=native /nats/LICENSE /usr/share/doc/nats-server/LICENSE
COPY detect/docker/requirements.lock /tmp/pins.txt
RUN python3 -m venv --system-site-packages /opt/cvkit/venv \
    && /opt/cvkit/venv/bin/pip install --no-cache-dir --require-hashes --only-binary=:all: -r /tmp/pins.txt \
    && /opt/cvkit/venv/bin/pip install --no-cache-dir --no-deps /tmp/wheels/*.whl \
    && rm -rf /tmp/wheels /tmp/pins.txt
ADD --checksum=sha256:427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7 \
    https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_tiny.onnx /opt/cvkit/models/yolox_tiny.onnx
ADD --checksum=sha256:c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063 \
    https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_s.onnx /opt/cvkit/models/yolox_s.onnx
ADD --checksum=sha256:452b11b7e0efbd019f1d9570d0c790e90416ad4ad29eec6003872d08443140ef \
    https://raw.githubusercontent.com/intel-iot-devkit/sample-videos/57978890822836f2b4743852f04f62fc511757e4/person-bicycle-car-detection.mp4 \
    /opt/cvkit/samples/person-bicycle-car-detection.mp4
COPY detect /opt/cvkit/src/detect
RUN /opt/cvkit/venv/bin/pip install --no-cache-dir --no-deps /opt/cvkit/src/detect \
    && install -m 0755 /opt/cvkit/src/detect/docker/entrypoint.sh /usr/local/bin/cvkit-entrypoint \
    && install -D -m 0644 /opt/cvkit/src/detect/THIRD_PARTY_NOTICES.md /opt/cvkit/THIRD_PARTY_NOTICES.md \
    && mkdir -p /config /data && cp /opt/cvkit/src/detect/docker/detect.toml /opt/cvkit/detect.example.toml \
    && /opt/cvkit/venv/bin/python -c "import gi; gi.require_version('Gst','1.0'); from gi.repository import Gst; Gst.init(None); \
missing=[e for e in 'rtspsrc rtph264depay rtph265depay h264parse h265parse qtdemux matroskademux mp4mux appsrc appsink \
decodebin avdec_h264 avdec_h265 videoconvert videoscale videorate jpegenc filesrc filesink queue'.split() if not Gst.ElementFactory.find(e)]; \
assert not missing, missing; import av, cv2, onnxruntime, nats; print('elements ok; av', av.__version__); \
c=av.open('/opt/cvkit/samples/person-bicycle-car-detection.mp4'); s=c.streams.video[0]; s.codec_context.options={'flags2':'+export_mvs'}; \
mvs=sum(f.side_data.get('MOTION_VECTORS') is not None for _, f in zip(range(10), c.decode(s))); \
assert mvs, 'libavcodec exports no motion vectors'; \
from cvkit_detect.motionvectors import load_library, libav_info, CODECS; lib=load_library(); \
assert lib.emd_mvprobe_codec_supported(CODECS['h265']), 'the probe has no H.265 motion vectors'; \
print('motion vectors ok, H.264 and H.265:', libav_info(lib))"
VOLUME ["/data"]
EXPOSE 4222
ENTRYPOINT ["/usr/bin/tini", "--", "cvkit-entrypoint"]
