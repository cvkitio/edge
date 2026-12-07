#!/usr/bin/env bash
# Copy the detect component and the emd sources it builds (Tier 0 inspector, motion-vector probe)
# to an edge box.
#   components/detect/deploy/sync.sh pi@<edge>
set -euo pipefail
HOST=${1:?usage: sync.sh user@edge}
HERE="$(cd "$(dirname "$0")/.." && pwd)"
# Pre-deploy gate: the detector's tests must pass (SKIP_TESTS=1 skips).
if [ -z "${SKIP_TESTS:-}" ]; then
  (cd "$HERE" && uv run -q --no-project --with pytest --with numpy --with onnxruntime --with opencv-python-headless --with av python -m pytest -q tests) || { echo "tests failed: not syncing" >&2; exit 1; }
fi
EMD="$HERE/../emd"
rsync -a --delete --exclude native --exclude __pycache__ --exclude .pytest_cache "$HERE/" "$HOST:cvkit-detect/"
rsync -a --delete "$EMD/src/emd_inspector.c" "$EMD/src/emd_mvgrid.c" "$EMD/src/emd_mvprobe.c" "$HOST:cvkit-detect/native/"
rsync -a --delete "$EMD/include/" "$HOST:cvkit-detect/native/include/"
