# Build tools for release/targets/{windows,deb}.sh: cross-compiling the inspector, assembling bundles,
# building and linting the .deb. Built for linux/amd64 (Windows bundle) and linux/arm64 (the .deb).
FROM debian:trixie-slim
ENV DEBIAN_FRONTEND=noninteractive PIP_BREAK_SYSTEM_PACKAGES=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 python3-pip git ca-certificates curl unzip xz-utils gcc libc6-dev dpkg-dev fakeroot lintian \
      pkg-config libavcodec-dev libavutil-dev \
      $( [ "$(dpkg --print-architecture)" = amd64 ] && echo gcc-mingw-w64-x86-64 ) \
    && rm -rf /var/lib/apt/lists/*
