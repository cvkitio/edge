#!/usr/bin/env bash
# cvkit-detect on macOS (Apple Silicon): unit tests, then the detector benchmark on the Neural Engine (CoreML)
# and the CPU. Run by mac-ci on the Mac mini from a clean clone of a pushed branch (never fork/PR code).
# Outputs go to ci-out/. Needs python3 and network access for pip and the pinned models; no secrets.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OUT="$ROOT/ci-out"; mkdir -p "$OUT"
cd "$ROOT/components/detect"
python3 -m venv .venv-ci
.venv-ci/bin/pip install -q --upgrade pip
.venv-ci/bin/pip install -q pytest numpy opencv-python-headless onnxruntime nats-py av
# unit tests that need no GStreamer or Hailo
.venv-ci/bin/python -m pytest -q tests/test_detectors.py tests/test_geometry.py tests/test_events.py \
  tests/test_gate_stats.py tests/test_motionvectors.py tests/test_appearance.py | tee "$OUT/pytest.txt"
# Apache-2.0 YOLOX models, pinned by checksum
M=~/.cache/cvkit-models; mkdir -p "$M"
for m in yolox_s:c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063 \
         yolox_tiny:427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7 \
         yolox_nano:c789161ed43c8269fcd4e67c67eeeb4e80c622da2eb296a20bc6007bd18a0b7d; do
  n=${m%%:*}; s=${m#*:}
  [ -f "$M/$n.onnx" ] || curl -fsSL -o "$M/$n.onnx" "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/$n.onnx"
  echo "$s  $M/$n.onnx" | shasum -a 256 -c -
done
for m in yolox_s yolox_tiny yolox_nano; do
  for p in CoreML CPU; do
    .venv-ci/bin/python -m cvkit_detect.bench --model "$M/$m.onnx" --providers $p -n 100 --json "$OUT/bench-$m-$p.json"
  done
done
sysctl -n machdep.cpu.brand_string > "$OUT/bench-machine.txt"
