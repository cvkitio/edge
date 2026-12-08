#!/usr/bin/env bash
# Regenerate walker_320x180.h264 and walker_320x180.h265, the synthetic clips
# test_mvprobe decodes: a textured square walking right and another swaying
# left and right, over a static textured ground. 15 fps, 6 s, Annex B with
# access unit delimiters, P-frames only, like a camera (the H.265 one also
# with a single reference frame; 180 rows is not a multiple of the 8-pixel
# coding block, so it is cropped by the conformance window too). Test
# tooling: the ffmpeg CLI is fine here (the clips are data, not code).
#   make_fixture.sh [h264|h265]     (default: both)
set -euo pipefail
cd "$(dirname "$0")"
SCENE=(
  -f lavfi -i "color=gray:s=320x180:r=15:d=6,format=gray,geq=lum='128+50*sin(X/3)*cos(Y/5)+30*sin((X+2*Y)/7)'" \
  -f lavfi -i "color=gray:s=32x32:r=15:d=6,format=gray,geq=lum='if(mod(floor(X/4)+floor(Y/4),2),230,30)'" \
  -filter_complex "[1]split[a][b];[0][a]overlay=x='10+5*n':y=40[g];[g][b]overlay=x='230+24*sin(2*PI*n/45)':y=120,format=yuv420p"
)
if [ "${1:-both}" != h265 ]; then
  ffmpeg -hide_banner -loglevel error -y "${SCENE[@]}" \
    -c:v libx264 -preset medium -tune zerolatency -bf 0 -g 30 -x264-params aud=1 \
    -f h264 walker_320x180.h264
fi
if [ "${1:-both}" != h264 ]; then
  ffmpeg -hide_banner -loglevel error -y "${SCENE[@]}" \
    -c:v libx265 -preset medium -tune zerolatency \
    -x265-params aud=1:bframes=0:ref=1:keyint=30:min-keyint=30:scenecut=0:log-level=error \
    -f hevc walker_320x180.h265
fi
