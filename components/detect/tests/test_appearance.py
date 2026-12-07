import numpy as np
import pytest

pytest.importorskip("cv2")
from cvkit_detect.appearance import AppearanceMemory, _prep, ssim  # noqa: E402


def scene(seed=0, noise=0.0, gain=1.0, car=True):
    rng = np.random.default_rng(seed)
    img = np.full((120, 200, 3), 40, np.uint8)
    if car:
        img[40:90, 60:150] = 200            # a bright car body in IR
        img[50:60, 70:100] = 90              # a window
    img = img.astype(np.float32) * gain + rng.normal(0, noise, img.shape)
    return np.clip(img, 0, 255).astype(np.uint8)


def test_ssim_same_object_despite_noise_and_ir_gain():
    a, b = _prep(scene(0)), _prep(scene(1, noise=12, gain=1.3))
    assert ssim(a, b) > 0.8
    assert ssim(a, _prep(scene(2, car=False) + np.random.default_rng(3).integers(0, 60, (120, 200, 3), dtype=np.uint8))) < 0.5


def test_memory_matches_only_same_family_on_overlapping_spot():
    frames = {"now": scene(0)}
    mem = AppearanceMemory(lambda b: frames["now"])
    box = (0.2, 0.2, 0.8, 0.8)
    mem.remember("vehicle", box, 0.0)
    frames["now"] = scene(5, noise=10)
    assert mem.matches("vehicle", box, 60.0)
    assert not mem.matches("person", box, 60.0)
    assert not mem.matches("vehicle", (0.85, 0.85, 0.95, 0.95), 60.0)     # elsewhere: not compared
    assert not mem.matches("vehicle", box, 60.0 + 5 * 3600)               # forgotten after the window


def test_memory_survives_a_failing_crop():
    mem = AppearanceMemory(lambda b: (_ for _ in ()).throw(RuntimeError("no frame")))
    mem.remember("vehicle", (0, 0, 1, 1), 0.0)
    assert mem.items == [] and not mem.matches("vehicle", (0, 0, 1, 1), 1.0)
