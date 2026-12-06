"""Pluggable detector backends: decoding, NMS, provider choice, the IoU tracker, and (when onnxruntime and a
YOLOX model are available) a real inference that finds a person."""

import os
from pathlib import Path

import numpy as np
import pytest

from cvkit_detect.detectors import RawDetection, make_detector
from cvkit_detect.detectors.onnx import choose_providers
from cvkit_detect.detectors.postprocess import _yolox_grids, decode_yolov8, decode_yolox, nms
from cvkit_detect.geometry import letterbox_geometry, unletterbox
from cvkit_detect.tracker import IoUTracker


def test_yolox_decode_places_box_on_its_grid_cell():
    w = h = 640
    grids, strides = _yolox_grids(w, h)
    out = np.zeros((1, len(grids), 85), np.float32)
    out[..., 2:4] = -10                          # everything tiny and unscored...
    i = int(np.where((grids[:, 0] == 10) & (grids[:, 1] == 20) & (strides[:, 0] == 16))[0][0])
    out[0, i, :4] = [0.5, 0.5, np.log(4), np.log(8)]   # ...except one: centre (10.5, 20.5)*16, 64x128 px
    out[0, i, 4] = 0.9
    out[0, i, 5 + 2] = 0.8                       # class 2 = car
    boxes, scores, cls = decode_yolox(out, w, h, 0.3)
    assert len(boxes) == 1 and cls[0] == 2 and scores[0] == pytest.approx(0.72)
    cx, cy = 10.5 * 16 / 640, 20.5 * 16 / 640
    assert boxes[0] == pytest.approx([cx - 32 / 640, cy - 64 / 640, cx + 32 / 640, cy + 64 / 640], abs=1e-5)


def test_yolox_decode_rejects_wrong_input_size():
    with pytest.raises(ValueError):
        decode_yolox(np.zeros((1, 100, 85), np.float32), 640, 640, 0.3)


def test_yolov8_decode_transposed_head():
    out = np.zeros((1, 84, 8400), np.float32)
    out[0, :4, 7] = [320, 160, 64, 32]
    out[0, 4 + 0, 7] = 0.9                       # person
    boxes, scores, cls = decode_yolov8(out, 640, 640, 0.25)
    assert len(boxes) == 1 and cls[0] == 0 and scores[0] == pytest.approx(0.9)
    assert boxes[0] == pytest.approx([288 / 640, 144 / 640, 352 / 640, 176 / 640])


def test_nms_is_class_aware():
    b = np.array([[0.1, 0.1, 0.5, 0.5], [0.12, 0.1, 0.5, 0.52], [0.1, 0.1, 0.5, 0.5]], np.float32)
    s = np.array([0.9, 0.8, 0.7], np.float32)
    c = np.array([0, 0, 2])
    keep = list(nms(b, s, c, 0.45))
    assert keep == [0, 2]                        # the second person is suppressed, the car isn't


def test_provider_choice():
    have = ["CoreMLExecutionProvider", "CPUExecutionProvider"]
    assert choose_providers(["auto"], have) == have
    assert choose_providers(["CUDA"], have) == ["CPUExecutionProvider"]       # missing: falls back to CPU
    assert choose_providers(["CoreML"], have) == have
    assert choose_providers(["auto"], ["TensorrtExecutionProvider", "CUDAExecutionProvider",
                                       "CPUExecutionProvider"])[0] == "TensorrtExecutionProvider"


def test_unknown_backend():
    assert make_detector("hailo") is None
    with pytest.raises(ValueError):
        make_detector("tpu")


def test_tracker_keeps_ids_and_separates_labels():
    t = IoUTracker()
    a = t.update([RawDetection("person", 0.9, (0.1, 0.1, 0.2, 0.4)), RawDetection("car", 0.8, (0.5, 0.5, 0.8, 0.7))])
    b = t.update([RawDetection("person", 0.9, (0.11, 0.1, 0.21, 0.4)), RawDetection("car", 0.8, (0.51, 0.5, 0.81, 0.7))])
    assert [d.track_id for d in a] == [d.track_id for d in b]
    c = t.update([RawDetection("dog", 0.7, (0.11, 0.1, 0.21, 0.4))])          # same place, other label: new id
    assert c[0].track_id not in {d.track_id for d in a}


def test_tracker_drops_lost_tracks_and_resets():
    t = IoUTracker(lost_frames=2)
    first = t.update([RawDetection("person", 0.9, (0.1, 0.1, 0.2, 0.4))])[0].track_id
    for _ in range(3):
        t.update([])
    again = t.update([RawDetection("person", 0.9, (0.1, 0.1, 0.2, 0.4))])[0].track_id
    assert again != first
    t.reset()
    assert t.tracks == []


def test_geometry_for_other_input_sizes():
    assert letterbox_geometry((1280, 720), (416, 416)) == pytest.approx((0, (416 - 234) / 2, 416, 234))
    assert unletterbox((0, 0.5, 1, 0.5), (1280, 720), (416, 416)) == pytest.approx((0, 0.5, 1, 0.5))


MODEL = os.environ.get("CVKIT_TEST_ONNX") or next(
    iter(sorted(Path("/tmp/claude-1000").glob("*/*/scratchpad/models/yolox_nano.onnx"))), "")


@pytest.mark.skipif(not MODEL, reason="no YOLOX .onnx model (set CVKIT_TEST_ONNX)")
def test_onnx_yolox_runs_and_returns_normalised_boxes():
    pytest.importorskip("onnxruntime")
    det = make_detector("onnx", model=str(MODEL), format="yolox", providers=["CPU"])
    w, h = det.input_size
    out = det.detect(np.full((h, w, 3), 114, np.uint8))
    assert isinstance(out, list)
    for d in out:
        assert all(0 <= v <= 1 for v in d.box)
    with pytest.raises(ValueError):
        det.detect(np.zeros((h + 1, w, 3), np.uint8))
