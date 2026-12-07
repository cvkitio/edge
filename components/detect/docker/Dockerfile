# syntax=docker/dockerfile:1.7
# cvkit-detect for any Linux machine (x86-64 or arm64): no Hailo needed. Tier 0 motion gate + ONNX Runtime
# detector (CPU by default) + a local NATS JetStream server, in one container.
#
#   docker build -f detect/docker/Dockerfile -t cvkit-detect components/      (context: the components dir)
#   docker run -d --name cvkit -v ./cvkit:/config -v cvkit-data:/data -p 4222:4222 cvkit-detect
#
# /config/detect.toml is your config (see detect/docker/detect.toml for a starting point); /data holds
# the NATS store and clips. The image ships Apache-2.0 YOLOX tiny and s models in /opt/cvkit/models.

FROM nats:2.10.24 AS nats

FROM debian:trixie-slim AS inspector
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev && rm -rf /var/lib/apt/lists/*
COPY emd/src/emd_inspector.c /src/emd_inspector.c
COPY emd/include /src/include
RUN gcc -O2 -shared -fPIC -I /src/include /src/emd_inspector.c -lm -o /libemd_inspector.so

FROM debian:trixie-slim
ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1 CVKIT_EMD_INSPECTOR=/opt/cvkit/lib/libemd_inspector.so
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 python3-venv python3-gi python3-numpy python3-opencv python3-av \
      gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 \
      gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-plugins-bad gstreamer1.0-libav \
      gstreamer1.0-vaapi ca-certificates tini \
    && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv --system-site-packages /opt/cvkit/venv \
    && /opt/cvkit/venv/bin/pip install --no-cache-dir "onnxruntime>=1.20,<2" "nats-py>=2.9,<3"
ADD --checksum=sha256:427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7 \
    https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_tiny.onnx /opt/cvkit/models/yolox_tiny.onnx
ADD --checksum=sha256:c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063 \
    https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_s.onnx /opt/cvkit/models/yolox_s.onnx
COPY --from=nats /nats-server /usr/local/bin/nats-server
COPY --from=inspector /libemd_inspector.so /opt/cvkit/lib/libemd_inspector.so
COPY detect /opt/cvkit/src/detect
RUN /opt/cvkit/venv/bin/pip install --no-cache-dir --no-deps /opt/cvkit/src/detect \
    && install -m 0755 /opt/cvkit/src/detect/docker/entrypoint.sh /usr/local/bin/cvkit-entrypoint \
    && mkdir -p /config /data && cp /opt/cvkit/src/detect/docker/detect.toml /opt/cvkit/detect.example.toml
VOLUME ["/data"]
EXPOSE 4222
ENTRYPOINT ["/usr/bin/tini", "--", "cvkit-entrypoint"]
