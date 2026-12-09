#!/usr/bin/env bash
# Build the LGPL libavcodec that gives cvkit-detect H.265 motion vectors.
#
#   components/detect/ffmpeg/build.sh [PREFIX]          (default PREFIX: /opt/cvkit/ffmpeg)
#
# FFmpeg 7.1.5 (checksum-pinned) plus patches/ (HEVC motion-vector export and the `mvs_only` decoder
# option), configured as an LGPL-2.1 build: no --enable-gpl, no --enable-nonfree, and the script stops
# if config.h says otherwise. Only libavcodec and libavutil, only the H.264 and HEVC decoders: the
# motion-vector probe (libemd_mvprobe.so) is the only user. Plus the tiny H.261 decoder, for what it
# drags in: the H.264 decoder exports motion vectors only when the mpegvideo decoder code is built
# (`if (CONFIG_MPEGVIDEODEC)` in h264dec.c), which configure offers no option for; without it a
# decoders-only build gives H.264 cameras no vectors, silently.
#
# The libraries are suffixed: libavcodec_cvkit.so.61, libavutil_cvkit.so.59 (pkg-config:
# libavcodec_cvkit, libavutil_cvkit). The Pi's Debian FFmpeg is also libavcodec.so.61, and the dynamic
# loader satisfies a dependency with any already-loaded library of the same soname, whichever directory
# it came from. Without the suffix, whichever copy loaded first (ours via the probe, or Debian's via
# gst-libav or PyAV) would serve the whole process. With it, the two never meet. Each library carries
# an rpath to PREFIX/lib, so nothing needs LD_LIBRARY_PATH or ld.so.conf.
#
# Needs: a C compiler, make, curl (or FFMPEG_TARBALL=/path/to/ffmpeg-7.1.5.tar.xz), patch, xz. On arm64
# no assembler is needed; on x86-64, nasm (or set NO_ASM=1).
set -euo pipefail
PREFIX=${1:-/opt/cvkit/ffmpeg}
HERE="$(cd "$(dirname "$0")" && pwd)"
VERSION=7.1.5
SHA256=de668509caf9e35e3cd162473441fdb29538c6d96ed080292b3cf9e6fc5d558f
WORK=${WORK:-$(mktemp -d)}
JOBS=${JOBS:-$(nproc)}

mkdir -p "$WORK" && cd "$WORK"
TARBALL=${FFMPEG_TARBALL:-$WORK/ffmpeg-$VERSION.tar.xz}
[ -f "$TARBALL" ] || curl -fsSL -o "$TARBALL" "https://ffmpeg.org/releases/ffmpeg-$VERSION.tar.xz"
echo "$SHA256  $TARBALL" | sha256sum -c -
rm -rf "ffmpeg-$VERSION" && tar xf "$TARBALL"
cd "ffmpeg-$VERSION"
for p in "$HERE"/patches/*.patch; do patch -p1 --forward --quiet < "$p"; done

asm=()
[ -n "${NO_ASM:-}" ] && asm=(--disable-x86asm)
# shellcheck disable=SC2086
./configure --prefix="$PREFIX" --build-suffix=_cvkit --enable-rpath \
  --disable-gpl --disable-nonfree --disable-version3 \
  --disable-everything --disable-programs --disable-doc --disable-static --enable-shared \
  --disable-autodetect --disable-network --enable-pic \
  --disable-avformat --disable-avdevice --disable-avfilter --disable-swscale --disable-swresample \
  --enable-decoder=h264,hevc,h261 \
  "${asm[@]}" ${EXTRA_CONFIGURE:-} | tee configure.log
# The licence line of configure's summary, and config.h, must both say LGPL.
grep -E '^License: LGPL version 2.1 or later$' configure.log
grep -qE '^#define CONFIG_GPL 0$' config.h
grep -qE '^#define CONFIG_NONFREE 0$' config.h
grep -qE '^#define CONFIG_VERSION3 0$' config.h
grep -qE '^#define CONFIG_MPEGVIDEODEC 1$' config.h   # H.264 motion-vector export
make -j"$JOBS"
make install
install -d "$PREFIX/share/cvkit-ffmpeg"
cp COPYING.LGPLv2.1 LICENSE.md "$PREFIX/share/cvkit-ffmpeg/"
cp "$HERE"/patches/*.patch "$PREFIX/share/cvkit-ffmpeg/"
cat > "$PREFIX/share/cvkit-ffmpeg/SOURCE" <<EOF
FFmpeg $VERSION, LGPL-2.1-or-later build, with the patches in this directory applied.
Source: https://ffmpeg.org/releases/ffmpeg-$VERSION.tar.xz (sha256 $SHA256)
Build script: components/detect/ffmpeg/build.sh in https://github.com/cvkitio/edge
EOF
echo "installed into $PREFIX"
