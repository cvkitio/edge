"""Config loading: per-camera gate overrides by name."""

from cvkit_detect import config


def test_gate_camera_overrides_by_name(tmp_path):
    p = tmp_path / "detect.toml"
    p.write_text('''
site = "home"
[model]
backend = "onnx"
onnx_model = "m.onnx"
[gate]
relearn_idle_s = 0
[gate.camera.garden]
relearn_idle_s = 10
mv_confirm_blob = 6
[gate.camera.porch]
hold_s = 5
[[camera]]
name = "garden"
url = "/tmp/a.mp4"
[[camera]]
name = "porch"
url = "/tmp/b.mp4"
gate = { hold_s = 2 }
[[camera]]
name = "hall"
url = "/tmp/c.mp4"
''')
    cfg = config.load(p)
    g = {c.name: c.gate_config(cfg.gate) for c in cfg.cameras}
    assert g["garden"].relearn_idle_s == 10 and g["garden"].mv_confirm_blob == 6
    assert g["porch"].hold_s == 2            # the camera's own gate = {...} wins
    assert g["hall"].relearn_idle_s == 0 and g["hall"] == cfg.gate
