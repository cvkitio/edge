#!/usr/bin/env bash
# Regenerate walker_320x180.h264, the synthetic clip test_mvprobe decodes:
# a textured square walking right and another swaying left and right, over a
# static textured ground. 15 fps, 6 s, H.264 Annex B with access unit
# delimiters, P-frames only. Test tooling: the ffmpeg CLI is fine here.
set -euo pipefail
cd "$(dirname "$0")"
ffmpeg -hide_banner -loglevel error -y \
  -f lavfi -i "color=gray:s=320x180:r=15:d=6,format=gray,geq=lum='128+50*sin(X/3)*cos(Y/5)+30*sin((X+2*Y)/7)'" \
  -f lavfi -i "color=gray:s=32x32:r=15:d=6,format=gray,geq=lum='if(mod(floor(X/4)+floor(Y/4),2),230,30)'" \
  -filter_complex "[1]split[a][b];[0][a]overlay=x='10+5*n':y=40[g];[g][b]overlay=x='230+24*sin(2*PI*n/45)':y=120,format=yuv420p" \
  -c:v libx264 -preset medium -tune zerolatency -bf 0 -g 30 -x264-params aud=1 \
  -f h264 walker_320x180.h264
